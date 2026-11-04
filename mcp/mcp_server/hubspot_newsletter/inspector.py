"""Discover the editable module structure of a HubSpot email.

Used to build and later re-verify the module mapping, and to prove a template
change has not invalidated it. Reads only; writes a sanitized snapshot.
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path

from .client import HubSpotClient
from .config import Settings

log = logging.getLogger(__name__)

# Fields that describe recipients or sending rather than design. They are
# dropped from snapshots so a fixture never carries list or contact data.
SANITIZE_KEYS = {"to", "from", "subscriptionDetails", "publishedByEmail", "previewKey",
                 "activeDomain", "webversion", "allEmailCampaignIds",
                 "primaryEmailCampaignId", "emailTemplateMode"}


def sanitize(email: dict) -> dict:
    clean = {k: v for k, v in email.items() if k not in SANITIZE_KEYS}
    clean.pop("businessUnitId", None)
    return clean


def widget_fields(widget: dict) -> list[str]:
    """Editable-looking fields inside a widget body."""
    body = widget.get("body") or {}
    skip = {"path", "module_id", "schema_version", "parent_widget_container",
            "css_class", "lineNumber", "startPosition"}
    return sorted(k for k in body if k not in skip)


def inventory(email: dict) -> dict:
    content = email.get("content") or {}
    widgets = content.get("widgets") or {}
    sections = ((content.get("flexAreas") or {}).get("main") or {}).get("sections") or []

    ordered = []
    for section in sections:
        for column in section.get("columns") or []:
            for name in column.get("widgets") or []:
                widget = widgets.get(name) or {}
                body = widget.get("body") or {}
                ordered.append({
                    "section": section.get("id"),
                    "column": column.get("id"),
                    "name": name,
                    "type": widget.get("type"),
                    "path": body.get("path"),
                    "fields": widget_fields(widget),
                    "preview": _preview(body),
                })

    unmapped = sorted(set(widgets) - {entry["name"] for entry in ordered})
    return {
        "email_id": email.get("id"),
        "name": email.get("name"),
        "state": email.get("state"),
        "template_path": content.get("templatePath"),
        "sections": len(sections),
        "widgets": len(widgets),
        "modules": ordered,
        "not_in_layout": [
            {"name": n, "type": (widgets[n] or {}).get("type"),
             "path": ((widgets[n] or {}).get("body") or {}).get("path")}
            for n in unmapped
        ],
    }


def _preview(body: dict) -> str:
    for key in ("html", "text", "value", "destination"):
        if body.get(key):
            return " ".join(str(body[key]).split())[:120]
    img = body.get("img") or {}
    if img.get("src"):
        return f"img: {img.get('src')}"
    return ""


def describe(report: dict) -> str:
    lines = [f"{report['name']}  ({report['email_id']}, {report['state']})",
             f"template: {report['template_path']}",
             f"{report['sections']} sections, {report['widgets']} widgets", ""]
    for entry in report["modules"]:
        lines.append(f"[{entry['section']}] {entry['name']}  {entry['path'] or entry['type']}")
        lines.append(f"    fields: {', '.join(entry['fields'])}")
        if entry["preview"]:
            lines.append(f"    {entry['preview']}")
    if report["not_in_layout"]:
        lines.append("")
        lines.append("not in layout (global fields):")
        for entry in report["not_in_layout"]:
            lines.append(f"    {entry['name']}  {entry['path'] or entry['type']}")
    return "\n".join(lines)


def inspect_email(settings: Settings, email_id: str, *, client: HubSpotClient | None = None,
                  snapshot_path: Path | None = None) -> dict:
    client = client or HubSpotClient(settings)
    email = client.get_email(email_id)
    if snapshot_path:
        Path(snapshot_path).write_text(json.dumps(sanitize(email), indent=2) + "\n")
        log.info("sanitized snapshot written to %s", snapshot_path)
    return inventory(email)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--email-id", required=True)
    parser.add_argument("--snapshot", default=None, help="write a sanitized JSON snapshot here")
    parser.add_argument("--json", action="store_true", help="print the inventory as JSON")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    report = inspect_email(Settings.from_env(), args.email_id,
                           snapshot_path=Path(args.snapshot) if args.snapshot else None)
    print(json.dumps(report, indent=2) if args.json else describe(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
