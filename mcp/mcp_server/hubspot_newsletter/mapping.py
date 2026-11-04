"""Map normalized newsletter content onto the cloned email's widgets.

The mapper only ever edits fields the mapping declares, on a deep copy of the
widget structure the service fetched from the clone. Unknown fields, styling,
and layout metadata are preserved by construction: nothing is rebuilt from
scratch.

Every mapped widget is checked against its expected module path before a write,
so a template change fails loudly instead of silently writing into the wrong
module.
"""

from __future__ import annotations

import copy
import logging
from typing import Any

from . import brand, renderer
from .exceptions import (
    HubSpotModuleNotFoundError,
    HubSpotModuleTypeError,
    HubSpotTemplateMismatchError,
    NewsletterValidationError,
)
from .models import Newsletter

log = logging.getLogger(__name__)

TEXT_WIDGET_TYPE = "text"


class ModuleMapper:
    def __init__(self, mapping: dict):
        self.mapping = mapping
        self.slots = mapping.get("slots") or {}

    # -- lookup ------------------------------------------------------------
    def _entry(self, entry: dict, *, label: str) -> tuple[str, str | None]:
        module = (entry or {}).get("module")
        path = (entry or {}).get("path")
        if not module:
            raise HubSpotTemplateMismatchError(f"mapping entry for {label} has no module name")
        return module, path

    def _widget(self, widgets: dict, entry: dict, *, label: str) -> dict:
        module, expected = self._entry(entry, label=label)
        widget = widgets.get(module)
        if widget is None:
            raise HubSpotModuleNotFoundError(
                f"mapped module {module!r} for {label} is missing from the cloned email",
                module=module,
            )
        if expected == TEXT_WIDGET_TYPE:
            if widget.get("type") != TEXT_WIDGET_TYPE:
                raise HubSpotModuleTypeError(
                    f"{label} expects a text widget at {module!r}, found {widget.get('type')!r}",
                    module=module,
                )
            return widget
        actual = (widget.get("body") or {}).get("path")
        if actual != expected:
            raise HubSpotModuleTypeError(
                f"{label} expects {expected!r} at {module!r}, found {actual!r}",
                module=module,
            )
        return widget

    # -- setters -----------------------------------------------------------
    def set_rich_text(self, widgets: dict, entry: dict, html: str, *, label: str) -> None:
        widget = self._widget(widgets, entry, label=label)
        widget["body"]["html"] = html

    def set_image(self, widgets: dict, entry: dict, *, src: str, alt: str,
                  link: str | None = None, label: str) -> None:
        widget = self._widget(widgets, entry, label=label)
        img = widget["body"].setdefault("img", {})
        img["src"] = src
        img["alt"] = alt
        # width/height are deliberately left as the template set them: the
        # email CSS scales the image, and overwriting them breaks the layout.
        if link:
            widget["body"]["link"] = link

    def set_button(self, widgets: dict, entry: dict, *, text: str, url: str,
                   label: str) -> None:
        widget = self._widget(widgets, entry, label=label)
        widget["body"]["text"] = text
        widget["body"]["destination"] = url
        # Explicit website-brand refresh requested by the operator. Preserve
        # padding, alignment, radius and other unknown module settings.
        widget['body']['background_color'] = brand.CTA_BACKGROUND
        widget['body']['font_style'].update(color=brand.CTA_TEXT, font=brand.BODY_FONT)

    def set_text(self, widgets: dict, entry: dict, value: str, *, label: str) -> None:
        widget = self._widget(widgets, entry, label=label)
        widget["body"]["value"] = value

    # -- whole-newsletter population --------------------------------------
    def validate(self, widgets: dict) -> dict:
        """Check every mapped module exists with the declared type.

        Returns a small report so the caller can log what it is about to touch.
        """
        checked = []
        for label, entry in self.slots.items():
            if label in ("listings", "articles"):
                continue
            self._widget(widgets, entry, label=label)
            checked.append(label)
        for group in ("listings", "articles"):
            for index, slot in enumerate(self.slots.get(group) or [], start=1):
                for kind, entry in slot.items():
                    self._widget(widgets, entry, label=f"{group}[{index}].{kind}")
                checked.append(f"{group}[{index}]")
        return {"validated": checked}

    def populate(self, content: dict, newsletter: Newsletter, *,
                 listing_slots: int, article_slots: int) -> dict:
        """Return new ``content`` with the newsletter applied.

        ``content`` is mutated on a deep copy; the caller's object is untouched.
        Slots with no content are unlinked from their column so the draft has no
        stale placeholder blocks, but their widget definitions are kept intact.
        """
        content = copy.deepcopy(content)
        style = content.setdefault('styleSettings', {})
        style.update(backgroundColor=brand.PAGE_BACKGROUND, bodyColor=brand.SURFACE,
                     primaryFont=brand.BODY_FONT, primaryFontColor=brand.TEXT)
        widgets = content.get("widgets") or {}

        if len(newsletter.listings) > len(self.slots.get("listings") or []):
            raise NewsletterValidationError(
                f"mapping has {len(self.slots.get('listings') or [])} listing slots, "
                f"newsletter has {len(newsletter.listings)}")
        if len(newsletter.articles) > len(self.slots.get("articles") or []):
            raise NewsletterValidationError(
                f"mapping has {len(self.slots.get('articles') or [])} article slots, "
                f"newsletter has {len(newsletter.articles)}")
        newsletter.check_capacity(listing_slots=listing_slots, article_slots=article_slots)

        if "headline" in self.slots and newsletter.headline:
            self.set_rich_text(widgets, self.slots["headline"],
                               renderer.render_headline(newsletter.headline), label="headline")
        if "intro" in self.slots:
            self.set_rich_text(widgets, self.slots["intro"],
                               renderer.render_intro(newsletter.intro), label="intro")
        if "body" in self.slots:
            self.set_rich_text(widgets, self.slots["body"],
                               renderer.render_body(newsletter.body), label="body")
        if "cta_line" in self.slots:
            self.set_rich_text(widgets, self.slots["cta_line"],
                               renderer.render_cta_line(newsletter.cta_line), label="cta_line")
        if "cta_button" in self.slots:
            self.set_button(widgets, self.slots["cta_button"], text=brand.CTA_BUTTON,
                            url=brand.CTA_URL, label="cta_button")

        unused: list[str] = []
        if not newsletter.listings and "listing_rule" in self.slots:
            unused.append(self.slots["listing_rule"]["module"])
        for index, slot in enumerate(self.slots.get("listings") or []):
            item = newsletter.listings[index] if index < len(newsletter.listings) else None
            if item is None:
                unused.append(slot["text"]["module"])
                unused.append(slot["image"]["module"])
                unused.append(slot["button"]["module"])
                continue
            label = f"listings[{index + 1}]"
            self.set_image(widgets, slot["image"], src=item.image_url,
                           alt=renderer.clean_alt(item.image_alt, item.title),
                           link=item.url, label=f"{label}.image")
            self.set_rich_text(widgets, slot["text"], renderer.render_listing(item),
                               label=f"{label}.text")
            self.set_button(widgets, slot["button"], text=brand.LISTING_CTA,
                            url=item.url, label=f"{label}.button")

        for index, slot in enumerate(self.slots.get("articles") or []):
            item = newsletter.articles[index] if index < len(newsletter.articles) else None
            if item is None:
                unused.append(slot["text"]["module"])
                unused.append(slot["image"]["module"])
                unused.append(slot["button"]["module"])
                continue
            label = f"articles[{index + 1}]"
            self.set_image(widgets, slot["image"], src=item.image_url,
                           alt=renderer.clean_alt(item.image_alt, item.title),
                           link=item.url, label=f"{label}.image")
            self.set_rich_text(widgets, slot["text"], renderer.render_article(item),
                               label=f"{label}.text")
            self.set_button(widgets, slot["button"], text=brand.ARTICLE_CTA,
                            url=item.url, label=f"{label}.button")

        if newsletter.preview_text and "preview_text" in self.slots:
            self.set_text(widgets, self.slots["preview_text"], newsletter.preview_text,
                          label="preview_text")

        log.info("populate: %d listings, %d articles, %d slots unlinked (%s)",
                 len(newsletter.listings), len(newsletter.articles), len(unused),
                 ",".join(unused[:4]))
        if unused:
            content["flexAreas"] = _unlink(content.get("flexAreas") or {}, unused)
            log.info("unlinked %d unused slots from the layout", len(unused))

        content["widgets"] = widgets
        return content


def _unlink(flex_areas: dict, names: list[str]) -> dict:
    """Remove widget names from their columns without deleting definitions.

    Sections are never pruned: an empty section renders nothing, while a
    removed section cannot be repopulated when a later issue needs the slot.
    """
    drop = set(names)
    for area in flex_areas.values():
        for section in area.get("sections") or []:
            for column in section.get("columns") or []:
                column["widgets"] = [w for w in column.get("widgets") or [] if w not in drop]
    return flex_areas
