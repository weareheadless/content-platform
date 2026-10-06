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

from . import config

log = logging.getLogger(__name__)


def build_tree(files: list[dict], sample_files: int | None = None) -> dict:
    """Build a compact folder tree from a flat file list.

    Args:
        files: List of file dicts, each with a `path` (e.g.
            "1.- KUNE - TULUM 101/1.- BROCHURE/KUNE_brochure.pdf") and
            `mimeType`.
        sample_files: Max sample file names to include per folder (defaults to
            config.TREE_SAMPLE_FILES). Shows the LLM what's in each folder
            without listing thousands of files.

    Returns:
        A nested dict describing the folder structure:
        {
          "root_files": [{"name": "...", "mime": "..."}, ...],  # sample
          "root_file_count": int,
          "folders": [
            {
              "name": "1.- KUNE - TULUM 101",
              "file_count": int,          # files directly in this folder
              "total_files": int,         # files in this folder + all descendants
              "sample_files": [...],      # up to `sample_files` names
              "subfolders": [ ... ],      # recursive
            }, ...
          ]
        }
    """
    if sample_files is None:
        sample_files = config.TREE_SAMPLE_FILES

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

    return _node_to_dict(root, sample_files)


def _node_to_dict(node: dict, sample_files: int) -> dict:
    """Convert an internal node to the compact dict form."""
    result = {
        "root_files": node["files"][:sample_files],
        "root_file_count": len(node["files"]),
        "folders": [],
    }
    for name, child in sorted(node["children"].items()):
        sub = _node_to_dict(child, sample_files)
        result["folders"].append({
            "name": name,
            "file_count": len(child["files"]),
            "total_files": len(child["files"]) + _count_descendants(child),
            "sample_files": [f["name"] for f in child["files"][:sample_files]],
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
        # Sample files directly in this folder.
        for fname in folder.get("sample_files", []):
            lines.append(f"{pad}  - {fname}")
        direct = folder.get("file_count", 0)
        extra = direct - len(folder.get("sample_files", []))
        if extra > 0:
            lines.append(f"{pad}  ... and {extra} more files here")
        # Recurse into subfolders.
        for sub in folder.get("subfolders", []):
            lines.append(f"{pad}  {sub['name']}/  ({sub['total_files']} files)")
            for fname in sub.get("sample_files", []):
                lines.append(f"{pad}    - {fname}")
            sub_extra = sub.get("file_count", 0) - len(sub.get("sample_files", []))
            if sub_extra > 0:
                lines.append(f"{pad}    ... and {sub_extra} more files here")

    return "\n".join(lines)
