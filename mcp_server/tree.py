# -*- coding: utf-8 -*-
"""
MCP Catalog — compact Drive folder tree builder.

Builds a compact, LLM-friendly summary of a development's Drive folder
structure from the flat file list (each file has a `path` like
"1.- KUNE - TULUM 101/1.- BROCHURE/KUNE_brochure.pdf").

The tree is used by the structure classifier to understand how a human
organized the folder (sub-developments vs. doc-type folders) WITHOUT sending
thousands of individual filenames to the LLM. Only folder names + file counts
+ root-level file names are included.
"""
import logging
from collections import defaultdict

log = logging.getLogger(__name__)

# Max root-level files to list by name (beyond this, just count them).
MAX_ROOT_FILES_LISTED = 30


def build_tree(files: list[dict]) -> dict:
    """Build a compact folder tree from a flat file list.

    Args:
        files: List of file dicts, each with a `path` (e.g.
            "1.- KUNE - TULUM 101/1.- BROCHURE/KUNE_brochure.pdf") and
            `mimeType`.

    Returns:
        A nested dict describing the folder structure:
        {
          "root_files": [{"name": "...", "mime": "..."}, ...],  # files in root
          "root_file_count": int,
          "folders": [
            {
              "name": "1.- KUNE - TULUM 101",
              "file_count": int,          # files directly in this folder
              "total_files": int,         # files in this folder + all descendants
              "subfolders": [ ... ],      # recursive
            }, ...
          ]
        }
    """
    # Build a tree of nodes: name -> {files: [...], children: {name: node}}
    root = {"files": [], "children": {}}

    for f in files:
        path = (f.get("path") or "").strip("/")
        if not path:
            continue
        parts = path.split("/")
        node = root
        # Navigate/create folder nodes for all but the last part (the file).
        for part in parts[:-1]:
            node = node["children"].setdefault(part, {"files": [], "children": {}})
        # Last part is the file name.
        node["files"].append({"name": parts[-1], "mime": f.get("mimeType", "")})

    return _node_to_dict(root)


def _node_to_dict(node: dict) -> dict:
    """Convert an internal node to the compact dict form."""
    result = {
        "root_files": node["files"][:MAX_ROOT_FILES_LISTED],
        "root_file_count": len(node["files"]),
        "folders": [],
    }
    for name, child in sorted(node["children"].items()):
        sub = _node_to_dict(child)
        result["folders"].append({
            "name": name,
            "file_count": len(child["files"]),
            "total_files": len(child["files"]) + _count_descendants(child),
            "subfolders": sub["folders"],
        })
    return result


def _count_descendants(node: dict) -> int:
    """Count all files in a node's descendants (recursive)."""
    total = 0
    for child in node["children"].values():
        total += len(child["files"]) + _count_descendants(child)
    return total


def tree_to_text(tree: dict, indent: int = 0) -> str:
    """Render the tree as indented text for the LLM prompt."""
    lines = []
    pad = "  " * indent

    if tree.get("root_files"):
        lines.append(f"{pad}[ROOT FILES]")
        for f in tree["root_files"]:
            lines.append(f"{pad}  {f['name']}")
        extra = tree.get("root_file_count", 0) - len(tree.get("root_files", []))
        if extra > 0:
            lines.append(f"{pad}  ... and {extra} more root files")

    for folder in tree.get("folders", []):
        lines.append(f"{pad}{folder['name']}/  ({folder['total_files']} files)")
        # Recurse into subfolders.
        for sub in folder.get("subfolders", []):
            lines.append(f"{pad}  {sub['name']}/  ({sub['total_files']} files)")
        # Note files directly in this folder (not in subfolders).
        direct = folder.get("file_count", 0)
        if direct > 0:
            lines.append(f"{pad}  [direct files: {direct}]")

    return "\n".join(lines)
