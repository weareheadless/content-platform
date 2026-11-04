"""Build the master newsletter template the pipeline clones.

The master is created once, by cloning an existing newsletter that already uses
the drag-and-drop editor and the brand's look, then adding fixed content slots
to the clone. The source email is never modified.

    python -m mcp_server.hubspot_newsletter.master --source 203947090014

The result is a DRAFT that a human must open in HubSpot once to confirm the
slots are editable. Nothing here sends or schedules anything.
"""

from __future__ import annotations

import argparse
import copy
import json
import logging
from pathlib import Path
from typing import Any

from .client import HubSpotClient
from .config import EXPECTED_MODULE_PATHS, Settings, load_mapping
from . import brand

log = logging.getLogger(__name__)

# Brand values read off the live template's styleSettings and existing modules.
BRAND = {
    "accent": brand.ACCENT,
    "accent_soft": brand.ACCENT_SOFT,
    "text": brand.TEXT,
    "heading_font": brand.HEADING_FONT,
    "body_font": brand.BODY_FONT,
    "surface": brand.SURFACE,
}

MODULE_IDS = {
    "rich_text": 1155639,
    "image": 1367093,
    "button": 1976948,
    "divider": 2191110,
}

LISTING_SLOTS = 4
ARTICLE_SLOTS = 3

# Section index ranges. Widget names follow the portal's own
# ``module-<section>-<column>-<index>`` convention so the editor treats them
# like any section it created itself.
SECTION_HEADLINE = 1
SECTION_INTRO = 2
SECTION_RULE_TOP = 3
SECTION_LISTINGS = 10      # 10..13
SECTION_RULE_ARTICLES = 20
SECTION_ARTICLES = 21      # 21..23


# ── widget factories ───────────────────────────────────────────────────────

def _widget(name: str, path: str, body: dict, *, order: int) -> dict:
    kind = path.rsplit("/", 1)[-1].replace("_email", "").replace("email_", "")
    module_id = MODULE_IDS.get(kind, body.get("module_id", 0))
    body = {"module_id": module_id, "path": path, "schema_version": 2,
            "parent_widget_container": None, **body}
    return {
        "body": body,
        "child_css": {},
        "css": {},
        "id": name,
        "label": None,
        "module_id": module_id,
        "name": name,
        "order": order,
        "smart_type": None,
        "styles": {},
        "type": "module",
    }


def _padding(top: int, bottom: int, sides: int = 40) -> dict:
    return {
        "padding-top": f"{top}px", "padding-bottom": f"{bottom}px",
        "padding-left": f"{sides}px", "padding-right": f"{sides}px",
    }


def rich_text_widget(name: str, html: str, *, top: int, bottom: int, order: int) -> dict:
    return _widget(name, EXPECTED_MODULE_PATHS["rich_text"], {
        "css_class": "dnd-module",
        "hs_enable_module_padding": True,
        "hs_wrapper_css": _padding(top, bottom),
        "html": html,
        "lineNumber": order,
        "startPosition": order * 10,
    }, order=order)


def image_widget(name: str, *, src: str, alt: str, link: str | None,
                 top: int, bottom: int, order: int, radius: int = 8,
                 width: int = 520, height: int = 340) -> dict:
    body: dict[str, Any] = {
        "alignment": "center",
        "corner_radius": radius,
        "corner_radius_unit": "px",
        "css_class": "dnd-module",
        "hs_enable_module_padding": True,
        "hs_wrapper_css": _padding(top, bottom),
        "img": {"alt": alt, "src": src, "width": width, "height": height},
        "lineNumber": order,
        "startPosition": order * 10,
        "stretch_on_mobile": True,
        "style": {"alignment": "center", "corner_radius": radius, "corner_radius_unit": "px"},
    }
    if link:
        body["link"] = link
    return _widget(name, EXPECTED_MODULE_PATHS["image"], body, order=order)


def button_widget(name: str, *, text: str, url: str, order: int,
                  top: int = 0, bottom: int = 28, align: str = "center") -> dict:
    return _widget(name, EXPECTED_MODULE_PATHS["button"], {
        "alignment": align,
        "background_color": brand.CTA_BACKGROUND,
        "corner_radius": 4,
        "css_class": "dnd-module",
        "destination": url,
        "font_style": {
            "color": brand.CTA_TEXT,
            "font": BRAND["body_font"],
            "size": {"units": "px", "value": 15},
            "styles": {"bold": True, "italic": False, "underline": False},
        },
        "hs_enable_module_padding": True,
        "hs_wrapper_css": _padding(top, bottom),
        "lineNumber": order,
        "make_full_width": False,
        "startPosition": order * 10,
        "text": text,
    }, order=order)


def divider_widget(name: str, *, top: int = 8, bottom: int = 8, order: int) -> dict:
    return _widget(name, EXPECTED_MODULE_PATHS["divider"], {
        "alignment": "center",
        "color": {"color": BRAND["accent_soft"], "opacity": 100},
        "css_class": "dnd-module",
        "height": 1,
        "hs_enable_module_padding": True,
        "hs_wrapper_css": _padding(top, bottom),
        "line_type": "solid",
        "lineNumber": order,
        "startPosition": order * 10,
        "width": 100,
    }, order=order)


# ── placeholder content ────────────────────────────────────────────────────

def _placeholder_rich(kind: str, index: int) -> str:
    eyebrow = (f'<p style="font-family: {brand.BODY_FONT}; font-size: 10px; font-weight: bold; '
               f'letter-spacing: 2.4px; text-transform: uppercase; color: {brand.EYEBROW}; '
               'margin: 0 0 10px;">{label}</p>')
    if kind == "headline":
        return (eyebrow.format(label="Riviera Maya · Market intelligence") +
                f'<h1 style="font-family: {brand.HEADING_FONT}; font-size: 30px; '
                f'line-height: 128%; letter-spacing: -0.4px; color: {brand.ACCENT}; '
                'margin: 0;">Newsletter headline slot</h1>')
    if kind == "intro":
        return (f'<p style="font-family: {brand.BODY_FONT}; font-size: 15px; '
                f'line-height: 175%; color: {brand.TEXT}; margin: 0 0 10px;">'
                'Intro paragraph slot.</p>')
    if kind == "bridge":
        return (f'<p style="font-family: {brand.BODY_FONT}; font-size: 15px; '
                f'line-height: 175%; color: {brand.TEXT}; margin: 0;">Bridge paragraph '
                'slot: the connection between the analysis and the property.</p>')
    if kind == "cta_line":
        return (f'<h2 style="font-family: {brand.HEADING_FONT}; font-size: 21px; '
                f'line-height: 135%; color: {brand.ACCENT}; margin: 0;">Talking through '
                'your own situation</h2>')
    if kind == "articles_heading":
        return (eyebrow.format(label="Analysis") +
                f'<h2 style="font-family: {brand.HEADING_FONT}; font-size: 24px; '
                f'line-height: 130%; letter-spacing: -0.3px; color: {brand.ACCENT}; '
                'margin: 0;">Market intel</h2>')
    if kind == "listing":
        return (eyebrow.format(label="Featured property") +
                f'<h3 style="font-family: {brand.HEADING_FONT}; font-size: 21px; '
                f'line-height: 132%; color: {brand.TEXT}; margin: 0 0 6px;">'
                f'Listing {index} title</h3>'
                f'<p style="font-family: {brand.BODY_FONT}; font-size: 12px; '
                f'letter-spacing: 1.6px; text-transform: uppercase; '
                f'color: {brand.ACCENT_SOFT}; margin: 0 0 8px;">'
                'USD 000,000 &middot; Location</p>'
                f'<p style="font-family: {brand.BODY_FONT}; font-size: 15px; '
                f'line-height: 165%; color: {brand.TEXT}; margin: 0;">'
                'Listing description slot.</p>')
    return (eyebrow.format(label="Market intel") +
            f'<h3 style="font-family: {brand.HEADING_FONT}; font-size: 20px; '
            f'line-height: 134%; color: {brand.TEXT}; margin: 0 0 6px;">'
            f'Article {index} title</h3>'
            f'<p style="font-family: {brand.BODY_FONT}; font-size: 15px; '
            f'line-height: 165%; color: {brand.TEXT}; margin: 0;">'
            'Article summary slot.</p>')


PLACEHOLDER_IMAGES = [
    ("https://21881116.fs1.hubspotusercontent-na1.net/hubfs/21881116/DSCF9599.jpg", "DSCF9599"),
    ("https://21881116.fs1.hubspotusercontent-na1.net/hubfs/21881116/FACHADA%20NOCHE.jpg", "FACHADA NOCHE"),
    ("https://21881116.fs1.hubspotusercontent-na1.net/hubfs/21881116/susilogo-wide.png", "susilogo-wide"),
]


def _placeholder_image(index: int) -> tuple[str, str]:
    return PLACEHOLDER_IMAGES[index % len(PLACEHOLDER_IMAGES)]


# ── slot layout ────────────────────────────────────────────────────────────

def build_layout(existing: dict) -> tuple[dict, dict, dict]:
    """Return (widgets, flex_areas, slot_mapping) for the master template.

    Listings and articles alternate image/text sides in two-column sections so
    the newsletter reads as a designed editorial page rather than a stack of
    full-width blocks. ``existing`` is the source email's ``content``; the logo,
    footer, and preview-text widgets are carried over untouched.
    """
    source_widgets = existing.get("widgets") or {}
    widgets: dict[str, dict] = {}
    sections: list[dict] = []
    mapping: dict[str, Any] = {"version": 1, "slots": {"listings": [], "articles": []}}
    order = 0

    def add_section(section_id: str, columns: list[list[str]],
                    widths: list[int] | None = None) -> None:
        # Column widths must total 12; split evenly when not given.
        if not widths:
            share, remainder = divmod(12, len(columns))
            widths = [share + (1 if i < remainder else 0) for i in range(len(columns))]
        sections.append({
            "id": section_id,
            "style": {"backgroundColor": brand.SURFACE, "backgroundType": "FULL",
                      "paddingTop": "0px", "paddingBottom": "0px"},
            "columns": [
                {"id": f"column-{section_id}-{index}", "width": widths[index],
                 "widgets": names}
                for index, names in enumerate(columns)
            ],
        })

    # Logo: carried over from the source, link corrected to the real site.
    logo = copy.deepcopy(source_widgets.get("module-0-0-0"))
    if logo:
        logo["body"]["link"] = brand.SITE_URL
        logo["body"]["hs_wrapper_css"] = _padding(36, 18)
        widgets["module-0-0-0"] = logo
        add_section("section-0", [["module-0-0-0"]])

    order += 1
    headline = "module-1-0-0"
    widgets[headline] = rich_text_widget(
        headline, _placeholder_rich("headline", 0), top=4, bottom=2, order=order)
    add_section("section-1", [[headline]])
    mapping["slots"]["headline"] = {"module": headline,
                                    "path": EXPECTED_MODULE_PATHS["rich_text"]}

    order += 1
    intro = "module-2-0-0"
    widgets[intro] = rich_text_widget(
        intro, _placeholder_rich("intro", 0), top=0, bottom=18, order=order)
    add_section("section-2", [[intro]])
    mapping["slots"]["intro"] = {"module": intro,
                                 "path": EXPECTED_MODULE_PATHS["rich_text"]}

    order += 1
    rule = "module-3-0-0"
    widgets[rule] = divider_widget(rule, top=0, bottom=16, order=order)
    add_section("section-3", [[rule]])

    # Articles first: they carry the argument, so they come before the property
    # that illustrates it.
    for i in range(ARTICLE_SLOTS):
        sec = SECTION_ARTICLES + i
        img = f"module-{sec}-0-0"
        text = f"module-{sec}-1-0"
        cta = f"module-{sec}-1-1"
        src, alt = _placeholder_image(i + 1)
        order += 1
        widgets[img] = image_widget(img, src=src, alt=alt, link=None,
                                    top=12, bottom=12, order=order, radius=2,
                                    width=520, height=340)
        order += 1
        widgets[text] = rich_text_widget(
            text, _placeholder_rich("article", i + 1), top=10, bottom=4, order=order)
        order += 1
        widgets[cta] = button_widget(cta, text="Read the analysis",
                                     url=brand.SITE_URL, order=order, bottom=16,
                                     align="left")
        add_section(f"section-{sec}-image", [[img]])
        add_section(f"section-{sec}", [[text, cta]])
        mapping["slots"]["articles"].append({
            "image": {"module": img, "path": EXPECTED_MODULE_PATHS["image"]},
            "text": {"module": text, "path": EXPECTED_MODULE_PATHS["rich_text"]},
            "button": {"module": cta, "path": EXPECTED_MODULE_PATHS["button"]},
        })

    # The bridge: the paragraph that connects the argument to the property.
    order += 1
    bridge = "module-30-0-0"
    widgets[bridge] = rich_text_widget(
        bridge, _placeholder_rich("bridge", 0), top=6, bottom=10, order=order)
    add_section("section-30", [[bridge]])
    mapping["slots"]["bridge"] = {"module": bridge,
                                  "path": EXPECTED_MODULE_PATHS["rich_text"]}

    for i in range(LISTING_SLOTS):
        sec = SECTION_LISTINGS + i
        img = f"module-{sec}-0-0"
        text = f"module-{sec}-1-0"
        cta = f"module-{sec}-1-1"
        src, alt = _placeholder_image(i)
        order += 1
        widgets[img] = image_widget(img, src=src, alt=alt, link=None,
                                    top=8, bottom=12, order=order,
                                    width=520, height=340)
        order += 1
        widgets[text] = rich_text_widget(
            text, _placeholder_rich("listing", i + 1), top=8, bottom=4, order=order)
        order += 1
        widgets[cta] = button_widget(cta, text="View the listing",
                                     url=brand.SITE_URL, order=order, bottom=14,
                                     align="left")
        add_section(f"section-{sec}-image", [[img]])
        add_section(f"section-{sec}", [[text, cta]])
        mapping["slots"]["listings"].append({
            "image": {"module": img, "path": EXPECTED_MODULE_PATHS["image"]},
            "text": {"module": text, "path": EXPECTED_MODULE_PATHS["rich_text"]},
            "button": {"module": cta, "path": EXPECTED_MODULE_PATHS["button"]},
        })

    # The standing call to action, always present.
    order += 1
    rule3 = "module-40-0-0"
    widgets[rule3] = divider_widget(rule3, top=14, bottom=14, order=order)
    order += 1
    cta_line = "module-40-0-1"
    widgets[cta_line] = rich_text_widget(
        cta_line, _placeholder_rich("cta_line", 0), top=0, bottom=12, order=order)
    order += 1
    cta_btn = "module-40-0-2"
    widgets[cta_btn] = button_widget(cta_btn, text=brand.CTA_BUTTON,
                                     url=brand.CTA_URL, order=order, bottom=26,
                                     align="left")
    add_section("section-40", [[rule3, cta_line, cta_btn]])
    mapping["slots"]["cta_line"] = {"module": cta_line,
                                    "path": EXPECTED_MODULE_PATHS["rich_text"]}
    mapping["slots"]["cta_button"] = {"module": cta_btn,
                                      "path": EXPECTED_MODULE_PATHS["button"]}

    # Footer and preview text: carried over untouched.
    footer = copy.deepcopy(source_widgets.get("module-9-0-2"))
    if footer:
        widgets["module-9-0-2"] = footer
        add_section("section-9", [["module-9-0-2"]])
    if "preview_text" in source_widgets:
        widgets["preview_text"] = copy.deepcopy(source_widgets["preview_text"])
        mapping["slots"]["preview_text"] = {"module": "preview_text", "path": "text"}

    flex_areas = copy.deepcopy(existing.get("flexAreas") or {})
    main = flex_areas.setdefault("main", {})
    main["sections"] = sections
    main.setdefault("boxFirstElementIndex", None)
    main.setdefault("boxLastElementIndex", None)
    main.setdefault("boxed", False)
    main.setdefault("isSingleColumnFullWidth", False)
    return widgets, flex_areas, mapping


# ── build + verify ─────────────────────────────────────────────────────────

def build_master(settings: Settings, *, source_email_id: str, name: str,
                 client: HubSpotClient | None = None) -> dict:
    client = client or HubSpotClient(settings)
    source = client.get_email(source_email_id)
    if source.get("archived"):
        raise ValueError(f"Source email {source_email_id} is archived")
    log.info("source %s: %s (%s)", source_email_id, source.get("name"), source.get("state"))

    content = source.get("content") or {}
    widgets, flex_areas, mapping = build_layout(content)

    clone = client.clone_email(source_email_id, name)
    email_id = str(clone["id"])
    log.info("cloned into draft %s", email_id)

    style = copy.deepcopy(content.get('styleSettings') or {})
    style.update(backgroundColor=brand.PAGE_BACKGROUND, bodyColor=brand.SURFACE,
                 primaryFont=brand.BODY_FONT, primaryFontColor=brand.TEXT,
                 secondaryFont=brand.BODY_FONT, secondaryFontColor=brand.TEXT_MUTED)
    for key in ('headingOneFont', 'headingTwoFont'):
        style.setdefault(key, {}).update(font=brand.HEADING_FONT, color=brand.ACCENT)
    style.setdefault('linksFont', {}).update(color=brand.ACCENT)
    client.update_email(email_id, {
        "name": name,
        "content": {"widgets": widgets, "flexAreas": flex_areas, 'styleSettings': style},
    })

    verified = client.get_email(email_id)
    vc = verified.get("content") or {}
    vwidgets = vc.get("widgets") or {}
    vsections = ((vc.get("flexAreas") or {}).get("main") or {}).get("sections") or []

    missing = sorted(set(widgets) - set(vwidgets))
    if missing:
        raise RuntimeError(f"widgets lost in the update: {missing}")
    if len(vsections) != len(flex_areas["main"]["sections"]):
        raise RuntimeError(
            f"layout did not persist: {len(vsections)} of "
            f"{len(flex_areas['main']['sections'])} sections")
    if verified.get("state") != "DRAFT" or verified.get("isPublished"):
        raise RuntimeError(f"master is not a draft: state={verified.get('state')}")

    mapping["template"] = {
        "email_id": email_id,
        "name": verified.get("name"),
        "source_email_id": source_email_id,
        "template_path": vc.get("templatePath"),
        "widgets": len(vwidgets),
        "sections": len(vsections),
    }
    return {
        "email_id": email_id,
        "name": verified.get("name"),
        "state": verified.get("state"),
        "widgets": len(vwidgets),
        "sections": len(vsections),
        "template_path": vc.get("templatePath"),
        "mapping": mapping,
    }


def write_mapping(mapping: dict, path: Path) -> Path:
    path = Path(path)
    path.write_text(json.dumps(mapping, indent=2) + "\n")
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True,
                        help="email ID to clone the template from")
    parser.add_argument("--name", default="MASTER — Susi newsletter template (do not send)")
    parser.add_argument("--mapping-out", default=None)
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    settings = Settings.from_env()
    result = build_master(settings, source_email_id=args.source, name=args.name)
    out = write_mapping(result["mapping"], Path(args.mapping_out or settings.mapping_file))
    print(json.dumps({k: v for k, v in result.items() if k != "mapping"}, indent=2))
    print(f"mapping written to {out}")
    print("Open this draft in HubSpot and confirm every slot is editable before "
          "setting HUBSPOT_MASTER_EMAIL_ID.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
