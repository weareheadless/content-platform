# -*- coding: utf-8 -*-
"""Shared deterministic READ -> WRITE -> CHECK result for publication tests."""
from __future__ import annotations

DEFAULT_BUNDLE = {
    "seo_title": "Alpha | Tulum",
    "meta_description": "Alpha in Tulum.",
    "intro_html": "<div><h2>Alpha</h2><p>Alpha in Tulum.</p></div>",
    "description_html": "<h2>Alpha</h2><p>Alpha in Tulum.</p>",
    "amenities_html": "<h2>Amenities</h2><ul><li>Pool</li></ul>",
    "es": {
        "seo_title": "Alpha | Tulum",
        "meta_description": "Alpha en Tulum.",
        "intro_html": "<div><h2>Alpha</h2><p>Alpha en Tulum.</p></div>",
        "description_html": "<h2>Alpha</h2><p>Alpha en Tulum.</p>",
        "amenities_html": "<h2>Amenidades</h2><ul><li>Alberca</li></ul>",
        "price_display": "",
    },
}


def flow_result(*, bundle=None, verified_facts=None, confidence=None,
                audit=None, removals=None, removed_sentences=None,
                spec_rows=None, fact_status=None,
                sources_newest="2026-06-01", status="ok", errors=None,
                failure_kind=None, model_calls=None):
    result = {
        "status": status,
        "errors": list(errors or []),
        "failure_kind": failure_kind,
        "bundle": DEFAULT_BUNDLE if bundle is None else bundle,
        "verified_facts": verified_facts,
        "rejected": [],
        "spec_rows": spec_rows if spec_rows is not None else {"en": [], "es": []},
        "removed_sentences": list(removed_sentences or []),
        "removals": list(removals or []),
        "audit": list(audit or []),
        "fact_status": fact_status,
        "confidence": confidence if confidence is not None else {
            "level": "high", "reasons": [],
            "sources_newest": sources_newest,
        },
        "sources_newest": sources_newest,
        "model_calls": model_calls or {
            "count": 3, "provider": "stub", "providers": ["stub"],
            "durations": [], "calls": [],
        },
    }
    return result
