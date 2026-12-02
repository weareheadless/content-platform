# -*- coding: utf-8 -*-
"""The Wix listing path must not depend on the legacy tree.

`susimacdonald` is a live consumer: it publishes listings from the catalog. That
path used to load its writer by file path out of `REAI_ROOT/webflow/wix_update.py`,
so a live site depended on a tree that is being deleted.

These tests freeze the two things that make the move safe:

1. the destination mapping, because a changed mapping renames Wix fields instead
   of updating them (a sync would silently create parallel columns), and
2. the import boundary, because a reaiupdate import creeping back in would make
   the deletion of that tree unsafe again.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from mcp_server import wix_writer

MCP_ROOT = Path(__file__).resolve().parent.parent

# Frozen from the original writer. A Wix sync maps logical fields onto these CMS
# columns; changing a value here writes a different field on the live site.
EXPECTED_FIELD_MAPPING = {
    "title_primary": "title",
    "title_long": "title12",
    "url_slug": "link-recipes-title",
    "url_absolute": "url",
    "short_intro_html": "shortDescription",
    "meta_text_1": "shortDescription1",
    "meta_text_2": "metaDescription",
    "price_text": "price",
    "price_range": "priceRange",
    "location": "location",
    "zone": "location1",
    "type": "type",
    "housing_type": "housingType",
    "bed": "bed",
    "bath": "bath",
    "title_html": "title1",
    "description_html": "introduction2",
    "amenities_html": "introduction22",
    "title_seo": "title2",
    "main_image": "image",
    "media_gallery": "mediagallery",
    "media_gallery_bottom": "mediaGalleryBottom",
    "address": "address",
}


def test_field_mapping_is_unchanged():
    assert wix_writer.FIELD_MAPPING == EXPECTED_FIELD_MAPPING


def test_wix_content_exposes_the_same_mapping():
    from mcp_server import wix_content

    assert wix_content.legacy_field_mapping() == EXPECTED_FIELD_MAPPING


def test_wix_content_imports_without_the_legacy_tree():
    """Importing the Wix path must not load anything from reaiupdate."""
    script = (
        "import sys;"
        f"sys.path.insert(0, {str(MCP_ROOT)!r});"
        "import mcp_server.wix_content, mcp_server.wix_service;"
        "loaded=[m for m in sys.modules if m=='reaiupdate' or m.startswith('reaiupdate.')];"
        "assert not loaded, loaded;"
        "print('ok')"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert "ok" in result.stdout


def test_writer_does_not_load_the_legacy_module_by_path():
    """The file-path loader is what made this a dependency; it must be gone.

    Comments and docstrings may still describe the old boundary, so this checks
    the executable code rather than the text.
    """
    import ast

    tree = ast.parse((MCP_ROOT / "mcp_server" / "wix_content.py").read_text())

    def attributes(node):
        return {
            child.attr
            for child in ast.walk(node)
            if isinstance(child, ast.Attribute)
        }

    referenced = attributes(tree)
    assert "REAI_ROOT" not in referenced, (
        "wix_content still resolves the writer from REAI_ROOT"
    )

    literals = {
        child.value
        for child in ast.walk(tree)
        if isinstance(child, ast.Constant) and isinstance(child.value, str)
    }
    assert "wix_update.py" not in literals, (
        "wix_content still names the legacy writer file in code"
    )
