# -*- coding: utf-8 -*-
"""
MCP Catalog — document classification.

Classifies Drive files into the dev_data/*.json doc-type taxonomy using
filename + folder-path keywords (EN/ES). Files that don't match any type
fall into "other" — those are surfaced to the user as a lead opportunity
("we have more documents, leave your email and an agent will send them").

The classifier is intentionally conservative: a file is only assigned a
specific type on a strong keyword match. Everything else is "other".
"""
import re

# ── Keyword tables (EN + ES) ───────────────────────────────────────────────

BROCHURE_KEYWORDS = [
    "brochure", "folleto", "presentacion", "presentation", "catalogo", "catalog",
    "dossier", "deck", "pitch", "flyer", "trifold", "brouchure", "brochuras",
    "amenidades", "amenities", "amenity",
]

PRICE_LIST_KEYWORDS = [
    "price list", "pricelist", "price-list", "lista de precios", "listado de precios",
    "precios", "prices", "price sheet", "tarifa", "tarifas", "rate card",
    "price table", "tabla de precios", "costos", "costs", "precio",
]

AVAILABILITY_KEYWORDS = [
    "availability", "disponibilidad", "inventory", "inventario", "available units",
    "unidades disponibles", "sold", "vendido", "reserved", "reservado",
    "availability map", "mapa de disponibilidad", "stock", "vacantes",
]

FINANCING_KEYWORDS = [
    "financing", "financiamiento", "payment plan", "plan de pago", "payment plans",
    "planes de pago", "mortgage", "hipoteca", "credito", "credit", "financing plan",
    "plan de financiamiento", "amortization", "amortizacion", "down payment",
    "enganche", "monthly payment", "pago mensual", "financing options",
    "payment schedule", "payment terms", "esquema de pagos", "contra entrega",
    "esquemas de pago", "metodos de pago", "politicas de pago",
    "programa de financiamiento", "planes de financiamiento",
]

# Some payment-plan filenames are stored inside a folder named "Price Lists".
# These phrases are stronger than the folder classification, but deliberately
# do not include the generic "discount" keyword because ordinary promotions are
# still valid promo documents.
FINANCING_FILENAME_KEYWORDS = [
    "financing program", "financing plan", "payment plan", "payment schedule",
    "payment terms", "plan de financiamiento", "plan de pago", "planes de pago",
    "esquema de pago", "esquema de pagos", "programa de financiamiento",
    "planes de financiamiento", "esquemas", "metodos de pago", "metodosdepago",
    "politicas de pago", "politicasdepago", "formas de pago", "formasdepago",
    "down payment", "enganche", "contra entrega", "descuentos autorizados",
    "discount schedule", "tabla de descuentos",
]

DEVELOPER_PROFILE_KEYWORDS = [
    "developer profile", "perfil del desarrollador", "about us", "acerca de",
    "about the developer", "company profile", "perfil de la empresa", "quienes somos",
    "who we are", "desarrollador", "developer", "our story", "nuestra historia",
    "the developer", "el desarrollador", "company", "empresa",
]

TECHNICAL_SPECS_KEYWORDS = [
    "technical specs", "especificaciones tecnicas", "specs", "specifications",
    "especificaciones", "technical specifications", "ficha tecnica", "tech sheet",
    "construction specs", "especificaciones de construccion", "blueprint",
    "planos", "plans", "structural", "estructural", "engineering", "ingenieria",
]

FINISHES_KEYWORDS = [
    "finishes", "acabados", "finish list", "lista de acabados", "finishing",
    "materiales", "materials", "spec sheet finishes", "interior finishes",
    "acabados interiores", "finish schedule", "carta de acabados",
]

MASTER_PLAN_KEYWORDS = [
    "master plan", "masterplan", "master-plan", "plan maestro", "site plan",
    "plano maestro", "layout", "master layout", "overall plan", "plan general",
    "site layout", "masterplanning",
]

VIDEO_TOUR_KEYWORDS = [
    "video tour", "video", "tour", "recorrido", "walkthrough", "walk-through",
    "3d tour", "virtual tour", "recorrido virtual", "drone", "aerial", "aereo",
]

PROMO_KEYWORDS = [
    "promo", "promotion", "promocion", "oferta", "offer", "discount", "descuento",
    "special offer", "oferta especial", "friends and family", "lanzamiento",
    "launch", "pre-launch", "preventa", "presale", "bonus", "bono", "deal",
    "special pricing", "precio especial", "limited time", "tiempo limitado",
    "grand opening", "inauguracion", "open house", "casa abierta",
]

# ── Image selection keywords (borrowed from image_processor.py) ────────────
# These score images for marketing quality. The system picks the top-scoring
# images rather than just the first N from the Drive listing.

# Gold mine: images that are ALWAYS the best marketing material.
GOLD_MINE_KEYWORDS = [
    "showroom", "model", "prototipo", "amuebleado", "furnished", "piloto",
    "render", "3d", "vista", "vistas",
]

# High priority: actual unit/residence photos.
HIGH_PRIORITY_IMAGE_KEYWORDS = [
    "residence", "residences", "apartment", "apartments", "condo", "condos",
    "unit", "units", "departamento", "residencia", "unidad", "unidades",
    "interior", "bedroom", "recamara", "habitacion", "suite", "master",
    "living", "sala", "kitchen", "cocina", "comedor", "dining", "bathroom",
    "bano", "banio",
]

# Medium priority: amenities, exterior, building shots.
MEDIUM_PRIORITY_IMAGE_KEYWORDS = [
    "amenities", "amenidades", "building", "exterior", "facade", "fachada",
    "views", "vistas", "common areas", "areas comunes", "pool", "alberca",
    "gym", "gimnasio", "lobby", "lounge", "rooftop", "azotea", "garden",
    "jardin", "beach", "playa", "terraza", "jacuzzi", "spa", "entrance",
    "entrada", "drone", "aerial", "paisaje",
]

# Low priority: generic gallery / detail shots (still useful, but not preferred).
LOW_PRIORITY_IMAGE_KEYWORDS = [
    "lifestyle", "gallery", "galeria", "details", "detalles", "decoracion",
    "decoration",
]

# Construction progress: images showing build evolution. These are NOT
# marketing material — they go to a separate construction_updates section
# with timestamps so users can track the development's progress over time.
# Scored below marketing images so they don't crowd the main gallery.
CONSTRUCTION_IMAGE_KEYWORDS = [
    "construction", "construccion", "obra", "building site",
    "progress", "avance", "under construction", "structure",
    "estructura", "foundation", "cimentacion", "roofing", "techado",
    "finishes", "acabados", "phase", "fase",
]

# Excluded: images that are NEVER marketing material (events, logos, etc.).
EXCLUDED_IMAGE_KEYWORDS = [
    "event", "party", "ceremony", "inauguration", "fiesta", "evento",
    "groundbreaking", "ribbon cutting", "opening", "social", "reunion",
    "artist", "logo", "logotipo",
    "signature", "firma", "screenshot", "captura",
]

# Image score weights.
IMAGE_SCORE_GOLD_MINE = 50
IMAGE_SCORE_HIGH = 30
IMAGE_SCORE_MEDIUM = 15
IMAGE_SCORE_CONSTRUCTION = 10  # Included but below marketing images.
IMAGE_SCORE_LOW = 5
IMAGE_SCORE_EXCLUDED = -999  # Never select excluded images.
IMAGE_SCORE_DEFAULT = 1

DOC_TYPE_RULES = [
    ("brochure", BROCHURE_KEYWORDS),
    ("price_list", PRICE_LIST_KEYWORDS),
    ("availability_map", AVAILABILITY_KEYWORDS),
    ("financing_plan", FINANCING_KEYWORDS),
    ("developer_profile", DEVELOPER_PROFILE_KEYWORDS),
    ("technical_specs", TECHNICAL_SPECS_KEYWORDS),
    ("finishes_list", FINISHES_KEYWORDS),
    ("master_plan", MASTER_PLAN_KEYWORDS),
    ("video_tour", VIDEO_TOUR_KEYWORDS),
    ("promo", PROMO_KEYWORDS),
]

# Priority order for tie-breaking (brochure/price_list win over generic).
TYPE_PRIORITY = {
    "price_list": 10,
    "promo": 9,
    "availability_map": 8,
    "financing_plan": 7,
    "brochure": 6,
    "developer_profile": 5,
    "technical_specs": 4,
    "finishes_list": 3,
    "master_plan": 2,
    "video_tour": 1,
    "other": 0,
}

# Words that indicate a file is NOT a development document (skip).
SKIP_KEYWORDS = [
    "invoice", "factura", "receipt", "recibo", "contract", "contrato",
    "deed", "escritura", "legal", "nota", "note", "internal", "interno",
    "private", "privado", "confidential", "confidencial", "draft", "borrador",
    "agenda", "meeting", "reunion", "minutes", "acta", "email", "correo",
    "whatsapp", "chat", "signature", "firma", "bank", "banco", "payment proof",
    "comprobante", "transfer", "transferencia", "tax", "impuesto", "nómina",
    # Sensitive / legal / transactional docs that must never be surfaced.
    "cuenta bancaria", "bank account", "cuenta", "iban", "swift", "clabe",
    "offer to purchase", "reservation letter", "carta de reserva", "reserva",
    "purchase agreement", "contrato de compraventa", "deposit", "deposito",
    "wire", "transferencia bancaria", "payment instructions", "instrucciones de pago",
    "w-9", "w9", "tax id", "rfc", "curp", "passport", "pasaporte", "id card",
    "identificacion", "identification", "power of attorney", "poder notarial",
]


def _norm(text: str) -> str:
    """Lowercase + strip accents for robust matching.

    Also normalizes word separators (_, -) to spaces so multi-word keywords
    like "model home" match filenames like "model_home.jpg".
    """
    if not text:
        return ""
    text = text.lower()
    text = text.replace("_", " ").replace("-", " ")
    # Strip common accents (á->a, é->e, ...)
    text = re.sub(r"[áàäâ]", "a", text)
    text = re.sub(r"[éèëê]", "e", text)
    text = re.sub(r"[íìïî]", "i", text)
    text = re.sub(r"[óòöô]", "o", text)
    text = re.sub(r"[úùüû]", "u", text)
    text = re.sub(r"[ñ]", "n", text)
    return text


def classify_file(file_name: str, folder_path: str = "", mime_type: str = "") -> str:
    """Classify a file into a doc type.

    Returns one of config.DOC_TYPES. Uses filename first (stronger signal),
    then folder path. Tie-breaks by TYPE_PRIORITY.
    """
    name_norm = _norm(file_name)
    path_norm = _norm(folder_path)

    # Skip administrative/private files entirely.
    for kw in SKIP_KEYWORDS:
        if kw in name_norm or kw in path_norm:
            return "skip"

    # Videos: only classify as video_tour if the name clearly indicates a
    # presentation/tour video. Generic videos (drone clips, raw footage) are
    # "other" — we don't want to surface random videos as the development's
    # official tour.
    if mime_type.startswith("video/"):
        for kw in VIDEO_TOUR_KEYWORDS + ["presentacion", "presentation", "video"]:
            if kw in name_norm or kw in path_norm:
                return "video_tour"
        return "other"

    # Images are never video_tour (drone photos, renders, etc.).
    if mime_type.startswith("image/"):
        # An image can still BE a key document: price lists, brochures,
        # availability maps, financing plans are often shared as .png/.jpg
        # (e.g. "lista de precios.png" in a "lista de precios" folder). Run
        # the keyword rules so those are captured as documents instead of
        # being dumped into "other" (where they'd be missed as price lists).
        # Generic photos (renders, unit shots) fall through to "other" and
        # are surfaced as gallery images.
        return _classify_name_or_path(name_norm, path_norm)

    return _classify_name_or_path(name_norm, path_norm)


def _classify_text(text: str) -> str:
    """Classify one text source using the normal priority table."""
    best_type = "other"
    best_priority = -1
    for doc_type, keywords in DOC_TYPE_RULES:
        if any(kw in text for kw in keywords):
            priority = TYPE_PRIORITY[doc_type]
            if priority > best_priority:
                best_type = doc_type
                best_priority = priority
    return best_type


def _classify_name_or_path(name_norm: str, path_norm: str) -> str:
    """Prefer a filename signal over a parent folder's organizational name."""
    # A payment-plan filename must not be promoted to price_list merely because
    # it lives under a folder called "Lista de precios". Keep explicit price-list
    # filenames as price_list when they also mention financing, since those are
    # commonly combined unit-price/payment documents.
    has_price_name = any(kw in name_norm for kw in PRICE_LIST_KEYWORDS)
    if (not has_price_name
            and any(kw in name_norm for kw in FINANCING_FILENAME_KEYWORDS)):
        return "financing_plan"

    name_type = _classify_text(name_norm)
    if name_type != "other":
        return name_type
    return _classify_text(path_norm)


_PRICE_EVIDENCE_RE = re.compile(
    r"\$|\b(?:USD|MXN|CAD|EUR|pesos?|d[oó]lares?|dollars?|euros?)\b",
    re.IGNORECASE,
)
_FINANCING_EVIDENCE_RE = re.compile(
    r"financ|payment\s+plan|payment\s+schedule|payment\s+terms|"
    r"esquema\s+de\s+pago|plan(?:es)?\s+de\s+pago|enganche|"
    r"down\s+payment|contra\s+entrega|descuento|discount",
    re.IGNORECASE,
)


def refine_document_type(doc_type: str, data: dict | None = None,
                         text: str = "") -> str:
    """Refine an ambiguous price-list classification after document extraction.

    Payment-plan sheets are often placed in a price-list folder and may have a
    generic filename. If extraction found payment terms but no unit-price range,
    and the source text has no price/currency evidence, the document is a
    financing plan rather than the price list buyers should download.
    """
    if doc_type != "price_list" or not isinstance(data, dict):
        return doc_type

    plan = data.get("financing_plan")
    price_range = data.get("price_range")
    if not plan or price_range not in (None, "", "null", "None"):
        return doc_type

    source_text = text or ""
    if source_text:
        if _PRICE_EVIDENCE_RE.search(source_text):
            return doc_type
        if not _FINANCING_EVIDENCE_RE.search(source_text):
            return doc_type
    return "financing_plan"


def classify_documents(files: list[dict]) -> list[dict]:
    """Classify a list of Drive file dicts; returns files with doc_type set."""
    out = []
    for f in files:
        f["doc_type"] = classify_file(
            f.get("name", ""), f.get("path", ""), f.get("mimeType", "")
        )
        out.append(f)
    return out


# Priority order for which doc types to download first (highest = most
# important). The key documents a buyer needs: brochure, price list,
# availability, financing. Everything else is secondary.
DOWNLOAD_PRIORITY = [
    "brochure",
    "price_list",
    "availability_map",
    "financing_plan",
    "developer_profile",
    "technical_specs",
    "finishes_list",
    "master_plan",
    "promo",
    "video_tour",
    "other",
]


def score_image(file: dict) -> int:
    """Score an image file for marketing quality based on filename + path.

    Returns a score where higher = better marketing material. Excluded images
    (events, logos, screenshots) get a very negative score and are filtered
    out entirely.

    Construction-progress images get a moderate score (10) — they're included
    but ranked below marketing images. They go to a separate
    ``construction_updates`` section in the payload with timestamps so users
    can track the development's evolution.

    Scoring tiers (borrowed from image_processor.py's priority system):
      - Gold mine (50): showroom, model, furnished, render, 3d
      - High (30): residence, unit, interior, bedroom, kitchen, bathroom
      - Medium (15): amenities, pool, gym, facade, exterior, drone
      - Construction (10): obra, avance, progress, structure
      - Low (5): lifestyle, gallery, details, decoration
      - Default (1): anything else
      - Excluded (-999): events, logos, screenshots
    """
    name_norm = _norm(file.get("name", ""))
    path_norm = _norm(file.get("path", ""))

    # Check exclusion first — these are NEVER marketing material.
    for kw in EXCLUDED_IMAGE_KEYWORDS:
        if kw in name_norm or kw in path_norm:
            return IMAGE_SCORE_EXCLUDED

    score = IMAGE_SCORE_DEFAULT

    # Gold mine keywords (highest priority).
    for kw in GOLD_MINE_KEYWORDS:
        if kw in name_norm or kw in path_norm:
            score = max(score, IMAGE_SCORE_GOLD_MINE)

    # High priority keywords.
    for kw in HIGH_PRIORITY_IMAGE_KEYWORDS:
        if kw in name_norm or kw in path_norm:
            score = max(score, IMAGE_SCORE_HIGH)

    # Medium priority keywords.
    for kw in MEDIUM_PRIORITY_IMAGE_KEYWORDS:
        if kw in name_norm or kw in path_norm:
            score = max(score, IMAGE_SCORE_MEDIUM)

    # Construction progress keywords (below marketing, but still included).
    for kw in CONSTRUCTION_IMAGE_KEYWORDS:
        if kw in name_norm or kw in path_norm:
            score = max(score, IMAGE_SCORE_CONSTRUCTION)

    # Low priority keywords.
    for kw in LOW_PRIORITY_IMAGE_KEYWORDS:
        if kw in name_norm or kw in path_norm:
            score = max(score, IMAGE_SCORE_LOW)

    return score


def detect_image_tag(file: dict) -> str | None:
    """Detect if an image is a construction-progress or showroom shot.

    Returns ``"construction"``, ``"showroom"``, or ``None``.
    Used by the scanner to tag images with a ``fresh_tag``, and by the
    catalog builder to split construction images into a separate timeline.

    Showroom keywords match first (they're more specific), then construction.
    """
    name_norm = _norm(file.get("name", ""))
    path_norm = _norm(file.get("path", ""))

    # Showroom/model/furnished — these are marketing gold, not construction.
    showroom_kw = ["showroom", "model home", "casa muestra", "decorated",
                   "amuebleado", "furnished", "piloto"]
    for kw in showroom_kw:
        if kw in name_norm or kw in path_norm:
            return "showroom"

    for kw in CONSTRUCTION_IMAGE_KEYWORDS:
        if kw in name_norm or kw in path_norm:
            return "construction"

    return None


def select_files_for_download(files: list[dict], max_files: int,
                              max_images: int, max_other: int,
                              max_per_type: int = 2) -> list[dict]:
    """Select which classified files to download, respecting a per-dev budget.

    Prioritizes the key documents (brochure, price list, availability,
    financing) first, then secondary docs, then a bounded gallery of images,
    then a few "other" docs. Enforces a hard cap on total files and a cap on
    how many of each doc type are taken (so we don't grab every brochure
    variant).

    Image selection uses keyword-based scoring (not just first N) to pick the
    best marketing images: showroom/furnished renders first, then unit
    interiors, then amenities/exteriors. Excluded images (events, construction,
    logos) are filtered out entirely.

    Args:
        files: Classified file dicts (each has doc_type + mimeType).
        max_files: Hard cap on total files selected.
        max_images: Max gallery images to select.
        max_other: Max "other" (unclassified) docs to select.
        max_per_type: Max docs of each key type to select (default 2).

    Returns:
        The selected subset of files, ordered by priority.
    """
    if not files:
        return []

    # Split into documents (PDFs + exportable Workspace docs + images that ARE
    # key documents) vs gallery images vs videos.
    #
    # Google Sheets/Slides/Docs are exportable to PDF and can carry price
    # lists / brochures, so they count as documents.
    #
    # Images classified as a KEY document type (price_list, brochure,
    # availability_map, financing_plan) are also documents — a price list or
    # brochure is often shared as a single .png/.jpg (e.g. "Lista de precios
    # 2024.png"). Treating them as gallery images would bury them in the image
    # pool (and possibly drop them entirely), so they must be prioritized as
    # documents. Only images classified as "other" are gallery images.
    KEY_DOC_TYPES = {"price_list", "brochure", "availability_map", "financing_plan"}
    docs = [f for f in files if f.get("mimeType") == "application/pdf"
            or f.get("mimeType") in ("application/vnd.google-apps.document",
                                     "application/vnd.google-apps.spreadsheet",
                                     "application/vnd.google-apps.presentation")
            or (f.get("mimeType", "").startswith("image/")
                and f.get("doc_type") in KEY_DOC_TYPES)]
    images = [f for f in files if f.get("mimeType", "").startswith("image/")
              and f.get("doc_type") not in KEY_DOC_TYPES]
    videos = [f for f in files if f.get("mimeType", "").startswith("video/")]

    selected: list[dict] = []
    budget = max_files
    type_count: dict[str, int] = {}

    # 1. Key documents by priority, capped per type. "other" docs are excluded
    #    here — they're capped separately in step 3.
    for doc_type in DOWNLOAD_PRIORITY:
        if doc_type == "other":
            continue
        if budget <= 0:
            break
        for f in docs:
            if f.get("doc_type") != doc_type:
                continue
            if type_count.get(doc_type, 0) >= max_per_type:
                break  # already took enough of this type
            selected.append(f)
            type_count[doc_type] = type_count.get(doc_type, 0) + 1
            budget -= 1
            if budget <= 0:
                break

    # 2. Bounded gallery of images — scored and ranked for marketing quality.
    if budget > 0 and images:
        # Score each image, filter out excluded, sort by score descending.
        scored = [(score_image(f), f) for f in images]
        scored = [(s, f) for s, f in scored if s > IMAGE_SCORE_EXCLUDED]
        scored.sort(key=lambda x: -x[0])  # highest score first
        for score, f in scored[:max_images]:
            if budget <= 0:
                break
            selected.append(f)
            budget -= 1

    # 3. A few "other" docs (unclassified PDFs) — lead opportunity.
    if budget > 0:
        other_docs = [f for f in docs if f.get("doc_type") == "other"]
        for f in other_docs[:max_other]:
            if budget <= 0:
                break
            selected.append(f)
            budget -= 1

    # 4. Videos (only if budget remains — low priority).
    if budget > 0:
        for f in videos[:2]:
            if budget <= 0:
                break
            selected.append(f)
            budget -= 1

    return selected
