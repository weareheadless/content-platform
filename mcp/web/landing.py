# -*- coding: utf-8 -*-
"""Dynamic per-development listing pages (iframe-embeddable).

Serves a read-only, server-rendered HTML "listing" for each development,
built LIVE from the MCP catalog via catalog.build_payload. Designed to be
embedded in a Webflow page with an <iframe> — Webflow owns the navbar and
contact form; this endpoint only renders the dynamic data card (gallery,
highlights, price/m², documents, construction progress).

Everything is read-only: no forms, no writes. Contact/email wiring lives in
Webflow.

Routes:
  GET /                          -> index (all developments, for browsing)
  GET /dev/{slug}                -> HTML listing for one development
  GET /dev/{slug}/doc/{doc_type} -> 302 to a freshly-signed URL for the dev's
                                    newest document of that type (stable CMS
                                    link; the file it serves always follows
                                    the freshest upload)
  GET /healthz                   -> health check

Run:  python web/landing.py  (or bin/launch_landing.sh)
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from jinja2 import Environment, FileSystemLoader, select_autoescape

from mcp_server import catalog, config, db, links

app = FastAPI(title="Casamigo listings")

_TEMPLATES = Path(__file__).resolve().parent / "templates"
_env = Environment(
    loader=FileSystemLoader(str(_TEMPLATES)),
    autoescape=select_autoescape(["html"]),
)

# These listing pages are DATA CARDS meant to be embedded as iframes inside the
# Webflow property pages (casamigo.net/property/{slug}). They are NOT standalone
# SEO pages — indexing them would create duplicate content with the Webflow
# listing and split ranking signals. So every response is noindex'd.
_NOINDEX_HEADERS = {"X-Robots-Tag": "noindex, nofollow"}

_DELIVERY_ICONS = catalog._DELIVERY_ICONS
_PRICE_SQM_LABELS = catalog._PRICE_SQM_LABELS


def _listing_context(dev: dict) -> dict:
    """Flatten catalog.build_payload into a template-ready context."""
    payload = catalog.build_payload(dev)
    structured = payload.get("structured") or {}
    psqm = payload.get("price_per_sqm") or {}
    psqm_rows = []
    for col in db.PRICE_SQM_COLUMNS:
        v = (psqm.get("values") or {}).get(col)
        if v is not None:
            psqm_rows.append({
                "label": _PRICE_SQM_LABELS.get(col, col),
                "value_fmt": f"{v:,.0f}",
            })
    conf = structured.get("confidence")
    return {
        "dev": payload["development"],
        "structured": structured,
        "confidence_pct": int(round(conf * 100)) if conf is not None else None,
        "price_per_sqm_currency": psqm.get("currency") or structured.get("currency") or "MXN",
        "price_per_sqm_rows": psqm_rows,
        "primary": payload["documents"]["primary"],
        "secondary": payload["documents"]["secondary"],
        "other": payload["documents"]["other"],
        "gallery": payload.get("gallery") or [],
        "construction": payload.get("construction_updates") or [],
        "videos": payload.get("videos") or [],
        "stats": payload.get("stats") or {},
        "delivery_icon": _DELIVERY_ICONS.get(payload["development"].get("delivery_status"), ""),
    }


@app.get("/healthz", response_class=PlainTextResponse)
def healthz() -> str:
    return "ok"


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    config.ensure_dirs()
    db.init_db()
    devs = db.list_active_developments(limit=500)
    return HTMLResponse(
        _env.get_template("index.html").render(devs=devs),
        headers=_NOINDEX_HEADERS,
    )


@app.get("/dev/{slug}", response_class=HTMLResponse)
def listing(slug: str) -> str:
    config.ensure_dirs()
    db.init_db()
    dev = db.get_public_development(slug)
    if dev is None:
        raise HTTPException(status_code=404, detail=f"Development '{slug}' not found")
    ctx = _listing_context(dev)
    return HTMLResponse(
        _env.get_template("landing.html").render(**ctx),
        headers=_NOINDEX_HEADERS,
    )


# Public doc-type token (in the URL) -> catalog doc_type. Deliberately a
# closed set: only official document types are linkable.
_DOC_TYPE_ALIASES = {
    "brochure": "brochure",
    "price-list": "price_list",
    "availability-map": "availability_map",
    "financing-plan": "financing_plan",
    "developer-profile": "developer_profile",
    "technical-specs": "technical_specs",
    "finishes-list": "finishes_list",
    "master-plan": "master_plan",
}


@app.get("/dev/{slug}/doc/{doc_type}")
def document_redirect(slug: str, doc_type: str):
    """302 to a freshly-signed URL for the dev's newest doc of this type.

    This is the PERMANENT address meant to be stored in Webflow CMS File
    fields (e.g. Listing Documentations -> price-list-url). The signature and
    the underlying file are resolved per request, so when the scanner ingests
    a newer price list from Drive this URL immediately serves it — no Webflow
    update needed. Signed links stay short-lived by design; only this route
    is stable.
    """
    config.ensure_dirs()
    db.init_db()
    real = _DOC_TYPE_ALIASES.get(doc_type.lower())
    if real is None:
        raise HTTPException(status_code=404, detail=f"Unknown document type '{doc_type}'")
    doc = catalog.freshest_document(slug, real)
    if doc is None:
        raise HTTPException(
            status_code=404,
            detail=f"No {real} document for development '{slug}'")
    url = links.make_document_url(doc["local_path"])
    if not url.startswith("http"):
        # PUBLIC_BASE_URL unset (local/dev mode) — nothing public to point at.
        raise HTTPException(status_code=404, detail="Document serving not configured")
    return RedirectResponse(url, status_code=302)


if __name__ == "__main__":
    import os

    import uvicorn

    uvicorn.run(
        app,
        host=os.getenv("MCP_LANDING_HOST", "127.0.0.1"),
        port=int(os.getenv("MCP_LANDING_PORT", "8766")),
    )
