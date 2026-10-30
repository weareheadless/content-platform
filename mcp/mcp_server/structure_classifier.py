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

from . import config, extractor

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


def _call_llm_json(prompt: str, max_tokens: int = 2000) -> dict | None:
    """Call the cheap text model with JSON mode via the configured provider."""
    if not config.TEXT_API_KEY:
        log.warning("TEXT_API_KEY not set — skipping structure classification")
        return None

    for attempt, budget in enumerate([max_tokens, max_tokens * 2]):
        try:
            content, finish = extractor.chat_completion(
                messages=[{"role": "user", "content": prompt}],
                model=config.TEXT_MODEL_ACTUAL,
                max_tokens=budget,
                response_format={"type": "json_object"},
                timeout=180,
                api_key=config.TEXT_API_KEY,
                base_url=config.TEXT_BASE_URL,
                extra_body={"thinking": {"type": "disabled"}} if config.TEXT_DISABLE_THINKING else None,
            )
            if not content:
                log.warning(f"LLM returned empty content (finish={finish})")
                continue
            try:
                return json.loads(content)
            except json.JSONDecodeError:
                log.warning(f"JSON parse failed (finish={finish}), "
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


# Sub-folder names that indicate a DOC-TYPE organization folder (the parent's
# own content), NOT a separate development. A top-level folder whose name is
# (mostly) one of these is the parent's content, not a sub-development.
_DOC_TYPE_FOLDER_TOKENS = {
    "brochure", "precios", "price", "prices", "presentacion", "presentaciones",
    "presentation", "presentations", "planos", "renders", "tipologias",
    "avance", "obra", "contratos", "ficha", "fact", "sheet", "showroom",
    "marketing", "formatos", "formats", "cuentas", "bancarias", "acabados",
    "finishings", "finishes", "master", "plan", "memoria", "descriptiva",
    "ventaneria", "carpinteria", "cv", "desarrollador", "developer", "roi",
    "inventario", "inventory", "disponibilidad", "availability", "esquema",
    "pagos", "payment", "chepinas", "fases", "fase", "fotos", "photos",
    "imagenes", "images", "galeria", "gallery", "videos", "video",
}


def _detect_sub_developments_deterministic(files: list[dict],
                                           parent_slug: str) -> list[dict]:
    """Deterministically detect complete sub-developments in an aggregate
    (developer) folder, WITHOUT relying on the LLM.

    A developer/aggregate folder contains MULTIPLE complete developments as
    top-level subfolders, each with its own BROCHURE + PRICE LIST + pictures.
    The LLM classifier is non-deterministic and sometimes misses these (it
    returned [] on a 1042-file folder that clearly held 5 projects). This
    regex/keyword pass is a reliable backstop.

    Heuristic: a top-level folder is a candidate sub-development if its name
    is NOT a doc-type organization folder (e.g. 'BROCHURE', 'PRECIOS') and it
    contains (recursively) at least one brochure-like and one price-list-like
    file. Returns a list of {name, path, is_complete, matches_known}.
    """
    from . import db

    # Group files by their top-level folder.
    top_level: dict[str, list[dict]] = {}
    for f in files:
        path = (f.get("path") or "").strip("/")
        if not path:
            continue  # root-level file belongs to parent
        top = path.split("/", 1)[0]
        top_level.setdefault(top, []).append(f)

    known = {d.get("name", "").lower(): d.get("slug")
             for d in db.list_developments(limit=100000)}

    def _is_doc_type_folder(name: str) -> bool:
        n = name.lower().replace("-", " ").replace("_", " ").replace(".", " ")
        words = set(w for w in n.split() if len(w) > 2)
        # If the folder name is dominated by doc-type tokens (and doesn't carry
        # a distinct project name), treat it as the parent's content folder.
        if not words:
            return True
        doc_hits = sum(1 for w in words if w in _DOC_TYPE_FOLDER_TOKENS)
        return doc_hits >= max(1, len(words) - 1)

    def _has_type(folder_files: list[dict], *tokens: str) -> bool:
        for f in folder_files:
            name = (f.get("name") or "").lower()
            path = (f.get("path") or "").lower()
            for tok in tokens:
                if tok in name or tok in path:
                    return True
        return False

    subs: list[dict] = []
    for top, top_files in top_level.items():
        if _is_doc_type_folder(top):
            continue
        # A complete development needs a brochure + price list (recursively).
        has_brochure = _has_type(top_files, "brochure", "presentacion",
                                 "presentation", "preventa", "pressventas",
                                 "deck", "folleto", "proyecto")
        has_price = _has_type(top_files, "precio", "price", "lista", "list",
                              "inventario", "inventory", "esquema", "pagos",
                              "payment", "disponibilidad", "availability")
        if not (has_brochure and has_price):
            continue
        # Match against known developments by name. Use word-boundary matching
        # to avoid short-substring false positives (e.g. 'hideaways' matching
        # 'awa'). Compare normalized names.
        matches_known = None
        tl = top.lower().replace("-", " ").replace("_", " ").strip()
        best = None
        for known_name, slug in known.items():
            kn = known_name.lower().replace("-", " ").replace("_", " ").strip()
            if not kn or len(kn) < 3:
                continue
            # Match if the known name appears as a whole word in the folder
            # name, or the folder name is essentially the known name.
            if kn in tl.split() or tl == kn or tl.startswith(kn + " "):
                if best is None or len(kn) > len(best[0]):
                    best = (kn, slug)
        if best:
            matches_known = best[1]
        # The first descendant in the lineage is the actual top-level child
        # root. A single folder ID is required before a candidate can be
        # created; missing lineage remains a review-only detection.
        top_folder_ids = {
            (f.get("folder_lineage") or [f.get("parent_folder_id")])[1]
            if len(f.get("folder_lineage") or []) > 1
            else f.get("parent_folder_id")
            for f in top_files
            if f.get("folder_lineage") or f.get("parent_folder_id")
        }
        subs.append({
            "name": top,
            "path": top,
            "folder_id": next(iter(top_folder_ids)) if len(top_folder_ids) == 1 else None,
            "has_brochure": has_brochure,
            "has_price_list": has_price,
            "has_gallery": True,
            "matches_known": matches_known,
            "is_complete": True,
        })
    return subs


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

    def _attach_folder_ids(items: list[dict]) -> list[dict]:
        """Carry the actual child root ID through the LLM structure result."""
        enriched = []
        for item in items:
            path = (item.get("path") or "").strip("/")
            candidates = set()
            for file_meta in files:
                file_path = (file_meta.get("path") or "").strip("/")
                if not path or not (file_path == path or file_path.startswith(path + "/")):
                    continue
                lineage = file_meta.get("folder_lineage") or []
                if len(lineage) > 1:
                    candidates.add(lineage[1])
                elif file_meta.get("parent_folder_id"):
                    candidates.add(file_meta["parent_folder_id"])
            copy = dict(item)
            if len(candidates) == 1:
                copy["folder_id"] = next(iter(candidates))
            enriched.append(copy)
        return enriched

    # Root files belong to the parent.
    root_files = [f for f in files if "/" not in (f.get("path") or "").strip("/")]

    # ── LLM is authoritative; deterministic is only a fallback ───────────
    # The folder structure is UNSTRUCTURED and changes between developers:
    # one day a folder is organized by city, another by development, another
    # by doc-type. The LLM understands this from the folder names (designed
    # for human browsing) and is the right judge of what is a real
    # sub-development vs. a city grouping vs. a doc-type folder.
    #
    # The deterministic regex pass is NON-DETERMINISTIC-LLM insurance ONLY:
    # it is used when the LLM fails or returns nothing, so a developer folder
    # still gets split into its properties. It must NEVER be merged on top of
    # a good LLM answer — doing so polluted e.g. amaru with false-positive
    # "sub-developments" (the city folders '1. TULUM', '2. PLAYA DEL CARMEN',
    # '3. CANCÚN') on top of the 15 real developments the LLM found.
    if result is not None:
        sub_developments = _attach_folder_ids(result.get("sub_developments") or [])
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
            "parent_files": parent_content_files(files, parent_slug, sub_developments),
            "flagged": flagged,
            "main_documents": main_documents,
            "fallback": False,
        }

    # LLM failed — fall back to the deterministic detection (or treat
    # everything as parent if none found).
    det_subs = _detect_sub_developments_deterministic(files, parent_slug)
    return {
        "sub_developments": det_subs,
        "root_files": root_files,
        "parent_files": parent_content_files(files, parent_slug, det_subs),
        "flagged": [],
        "main_documents": [],
        "fallback": not det_subs,
    }


# ── Shared sub-development handling (single source of truth) ──────────────
# The crawl, scanner, and any future pipeline all use these to decide whether
# a detected sub-development should become its own development and to create
# it. Keeping this here (not duplicated in each script) means every pipeline
# applies the SAME structure design the LLM produced.


def names_match(name: str, slug: str) -> bool:
    """Heuristic: does a sub-development name refer to the parent dev?

    A doc-type folder like 'BROCHURE BAIKAL' or 'PRECIOS Y DISPONIBILIDAD
    BAIKAL' contains the parent's name ('baikal') and is the parent's own
    content folder, NOT a separate sub-development. Same guard used by the
    crawl and scanner — prevents stripping the parent of its key documents.
    """
    if not name or not slug:
        return False
    n = name.lower().replace("-", " ").replace("_", " ").strip()
    s = slug.lower().replace("-", " ").replace("_", " ").strip()
    slug_words = [w for w in s.split() if len(w) > 2]
    if not slug_words:
        return False
    return all(w in n for w in slug_words)


def should_create_sub_development(parent_slug: str, sub: dict) -> tuple[bool, str]:
    """Decide whether a detected sub-development should become its own dev.

    Returns (should_create, reason). A sub-development is created only when:
      - it is NOT the parent's own content folder (name matches parent);
      - it is a complete development;
      - it does NOT match a known development (which has its own folder);
      - no development with that name/slug already exists.
    """
    name = sub.get("name") or ""
    matches_known = sub.get("matches_known")
    is_complete = sub.get("is_complete", False)

    from . import db
    if name and parent_slug and names_match(name, parent_slug):
        return False, f"matches parent name — treating as parent's content folder"
    if not is_complete:
        return False, "not a complete development"
    if matches_known:
        return False, f"matches known '{matches_known}' — already has its own folder"
    if not sub.get("folder_id"):
        return False, "missing actual child folder ID — leaving as review-only detection"
    existing = db.get_development_by_name(name)
    if existing:
        return False, f"already exists as '{existing['slug']}'"
    slug = db.slugify(name)
    if db.get_development(slug):
        return False, f"slug '{slug}' already exists"
    return True, ""


def parent_content_files(files: list[dict], parent_slug: str,
                         sub_developments: list[dict]) -> list[dict]:
    """Return files owned by the parent, including incomplete content folders.

    Structure models can identify a folder as a possible child without enough
    evidence to create a new development. Those files are still source material
    and must be ingested under the parent. Only complete new children and
    children that already have their own known development are excluded.
    """
    result = [
        file for file in files
        if "/" not in (file.get("path") or "").strip("/")
    ]
    for sub in sub_developments or []:
        should_create, reason = should_create_sub_development(parent_slug, sub)
        if should_create or reason.startswith("matches known") \
                or reason.startswith("already exists") or reason.startswith("slug '"):
            continue
        path = (sub.get("path") or sub.get("name") or "").strip("/")
        if not path:
            continue
        prefix = path + "/"
        result.extend(
            file for file in files
            if (file.get("path") or "").strip("/") == path
            or (file.get("path") or "").strip("/").startswith(prefix)
        )

    unique = {}
    for file in result:
        key = file.get("id") or (file.get("path"), file.get("name"))
        unique[key] = file
    return list(unique.values())


def create_sub_development(parent_slug: str, sub: dict) -> str | None:
    """Create a new development for a sub-development. Returns its slug.

    Returns None if the sub-development should not be created (or already
    exists). Shared by the crawl and scanner so both create sub-developments
    identically from the same structure design.
    """
    from . import db
    name = sub.get("name") or ""
    path = sub.get("path") or ""
    should, reason = should_create_sub_development(parent_slug, sub)
    if not should:
        log.info(f"[{parent_slug}] Sub-folder '{name}' {reason} — skipping")
        return None
    slug = db.slugify(name)
    log.info(f"[{parent_slug}] Creating new development '{name}' (slug={slug}) from sub-folder '{path}'")
    folder_id = sub["folder_id"]
    inserted = db.insert_development({
        "slug": slug,
        "name": name,
        "location": None,
        "property_type": None,
        "delivery": None,
        "zone": None,
        "marketer": None,
        "drive_url": f"https://drive.google.com/drive/folders/{folder_id}",
        "drive_folder_id": folder_id,
        "summary": f"Sub-development of {parent_slug} (folder: {path})",
        "price_range": None,
        "unit_configs": None,
        "status": None,
        "last_verified": None,
        "source": "sub_development",
    }, lifecycle_state="candidate", seed_policy="protected",
       canonical_source="sub_development")
    if not inserted:
        return None
    db.add_drive_mapping(
        slug, folder_id, f"https://drive.google.com/drive/folders/{folder_id}",
        mapping_state="proposed", folder_kind="unknown", source="sub_development",
    )
    return slug
