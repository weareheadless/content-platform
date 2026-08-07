# -*- coding: utf-8 -*-
"""
MCP Catalog — LLM structure classifier.

Reads a compact folder tree (see tree.py) plus the list of known development
names, and identifies:
  - which sub-folders are COMPLETE developments (brochure + price list +
    pictures) that should be processed as their own development
  - which sub-folders are just doc-type organization (single dev's folders)
  - which root-level files belong to the parent development
  - duplicate/ambiguous hierarchies to flag for human review

This mirrors how a human browses Drive: the folder names carry the structure.
We send ONLY the compact tree (folder names + counts + root file names), never
thousands of individual filenames.

The regex classifier remains the fallback if the LLM call fails.
"""
import json
import logging

from . import config

log = logging.getLogger(__name__)

STRUCTURE_PROMPT = """You are analyzing the Google Drive folder structure of a real-estate development in the Riviera Maya.

We list PROPERTIES, not developers. A sub-folder that is a COMPLETE development (has a brochure + price list + pictures) is a valid property and should be processed as its own development.

Here is the compact folder tree (folder names + file counts; root files listed by name):

{tree}

Here are the KNOWN developments already in our catalog (name -> slug):
{known}

Analyze the structure and return ONLY JSON with this exact schema:
{{
  "sub_developments": [
    {{
      "name": "the sub-development name (e.g. 'KUNE - TULUM 101')",
      "path": "the folder path relative to root (e.g. '1.- KUNE - TULUM 101')",
      "has_brochure": true,
      "has_price_list": true,
      "has_gallery": true,
      "matches_known": "slug of a known development this matches, or null",
      "is_complete": true
    }}
  ],
  "root_files_belong_to_parent": true,
  "main_documents": [
    {{
      "file": "exact file name",
      "path": "folder path relative to root where the file lives ('' if it is a root-level file, e.g. '1_Presentaciones - Presentations')",
      "doc_type": "brochure | price_list | availability_map | financing_plan | developer_profile | technical_specs | finishes_list | master_plan | promo | other",
      "reason": "why this is the main <doc_type> (e.g. 'presentation/preventa deck with project overview')"
    }}
  ],
  "flag_for_review": [
    {{
      "name": "folder name",
      "path": "folder path",
      "reason": "why this needs human review (e.g. 'duplicate valid hierarchy for X')"
    }}
  ]
}}

Rules:
- A sub-folder is a COMPLETE development if it contains (or its descendants contain) a brochure, a price list, and pictures. Mark is_complete=true.
- CRITICAL: A folder is NOT a sub-development if it is clearly a DOC-TYPE ORGANIZATION folder for the parent development. These folders are named after the document type (e.g. 'BROCHURE', 'PRECIOS', 'PRESENTACIÓN', 'PLANOS', 'RENDERS', 'TIPOLOGIAS', 'AVANCE DE OBRA', 'CONTRATOS', 'FICHA TECNICA', 'MEMORIA DESCRIPTIVA', 'SHOWROOM', 'CV DESARROLLADOR') and often include the parent dev's name (e.g. '1.-BROCHURE BAIKAL', '3.-PRECIOS Y DISPONIBILIDAD BAIKAL'). These are the PARENT's own content folders — do NOT list them as sub_developments. Only list a folder as a sub_development if it is a genuinely SEPARATE property with its own distinct name (e.g. 'KUNE - TULUM 101' inside a developer's folder).
- If a sub-development matches a KNOWN development (by name), set matches_known to that slug.
- If the same development appears to have 2+ different valid folder hierarchies, put the 2nd+ in flag_for_review with reason "duplicate valid hierarchy".
- root_files_belong_to_parent: true if the files directly in the root belong to the parent development (not a sub-development).
- main_documents: IDENTIFY the key documents for the PARENT development by their content/name, even if the filename does NOT contain an obvious keyword. Look at BOTH root-level files AND files inside obvious content folders (e.g. folders named 'Presentaciones', 'Presentations', 'Brochure', 'Precios', 'Prices', 'Inventory', 'Ficha Tecnica', 'Fact Sheet'). A real-estate folder almost always contains a presentation/brochure document (often named things like 'Preventa Escritorio', 'PRESSVENTAS', 'Presentación', 'Deck', 'Proyecto', 'Folleto', or a marketing PDF) and often a price list. Use your understanding of what these documents are to classify them correctly. Only list files that are clearly one of the key doc types; do NOT list floor plans, renders, photos, or registration forms as main documents. If a file is clearly the presentation/brochure, mark it brochure even if its name is unusual. Set the 'path' to the folder where the file lives ('' for root-level files).
- Do NOT invent data. Only report what the tree shows.
- Keep it concise."""


def _call_llm_json(prompt: str, max_tokens: int = 800) -> dict | None:
    """Call the cheap text model with JSON mode via OpenRouter."""
    from openai import OpenAI

    if not config.OPENROUTER_API_KEY:
        log.warning("OPENROUTER_API_KEY not set — skipping structure classification")
        return None

    client = OpenAI(
        api_key=config.OPENROUTER_API_KEY,
        base_url="https://openrouter.ai/api/v1",
    )

    for attempt, budget in enumerate([max_tokens, max_tokens * 2]):
        try:
            resp = client.chat.completions.create(
                model=config.LLM_TEXT_MODEL,
                messages=[{"role": "user", "content": prompt}],
                max_tokens=budget,
                temperature=0.0,
                response_format={"type": "json_object"},
                timeout=120,
            )
            content = resp.choices[0].message.content
            if not content:
                log.warning(f"LLM returned empty content (finish={resp.choices[0].finish_reason})")
                continue
            try:
                return json.loads(content)
            except json.JSONDecodeError:
                log.warning(f"JSON parse failed (finish={resp.choices[0].finish_reason}), "
                            f"retrying with budget {budget * 2}")
                continue
        except Exception as e:
            log.warning(f"LLM structure classification failed: {e}")
            return None

    return None


def classify_structure(tree: dict, known_developments: list[dict]) -> dict | None:
    """Classify a folder tree to find sub-developments.

    Args:
        tree: The compact tree from tree.build_tree().
        known_developments: List of {name, slug} for known developments.

    Returns:
        The LLM's JSON classification, or None on failure (caller falls back
        to regex classifier).
    """
    from . import tree as tree_mod

    tree_text = tree_mod.tree_to_text(tree)
    known_text = "\n".join(
        f"{d.get('name')} -> {d.get('slug')}" for d in known_developments
    ) or "(none)"

    prompt = STRUCTURE_PROMPT.format(tree=tree_text, known=known_text)
    return _call_llm_json(prompt)


def resolve_sub_developments(files: list[dict], parent_slug: str) -> dict:
    """Detect sub-developments in a folder and decide how to handle them.

    Uses the LLM structure classifier to identify complete sub-developments
    (brochure + price list + pictures). Returns a plan:
      - sub_developments: list of {name, path, matches_known, is_complete}
      - root_files: files that belong to the parent (root-level)
      - flagged: list of {name, path, reason} needing human review
      - fallback: True if the LLM failed and we should use regex behavior

    Args:
        files: Flat file list (each with `path` and `mimeType`).
        parent_slug: The parent development's slug.

    Returns:
        A dict with the plan (see above).
    """
    from . import db, tree as tree_mod

    # Build the compact tree.
    tree = tree_mod.build_tree(files)

    # Known developments (for matching sub-developments).
    known = [
        {"name": d.get("name"), "slug": d.get("slug")}
        for d in db.list_developments(limit=100000)
    ]

    result = classify_structure(tree, known)
    if result is None:
        # LLM failed — fall back to regex behavior (treat everything as parent).
        return {
            "sub_developments": [],
            "root_files": files,
            "flagged": [],
            "main_documents": [],
            "fallback": True,
        }

    # Root files belong to the parent.
    root_files = [f for f in files if "/" not in (f.get("path") or "").strip("/")]

    sub_developments = result.get("sub_developments") or []
    flagged = result.get("flag_for_review") or []
    main_documents = result.get("main_documents") or []

    # Flag any sub-development that needs review (duplicate hierarchy).
    for item in flagged:
        db.add_review_item(
            parent_slug, item.get("name"), item.get("path"),
            item.get("reason") or "duplicate valid hierarchy",
        )

    return {
        "sub_developments": sub_developments,
        "root_files": root_files,
        "flagged": flagged,
        "main_documents": main_documents,
        "fallback": False,
    }
