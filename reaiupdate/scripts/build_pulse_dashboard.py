#!/usr/bin/env python3
"""Build a new, local Pulse release directory. Never publish or replace a release.

This is the replacement public Pulse producer: MCP catalog -> JSON/CSV -> Webflow
embed. It imports no Qdrant, news_processor, Webflow API client or credentials.
"""
from __future__ import annotations

import argparse
import html
import json
from pathlib import Path
import shutil
import sys
import tempfile
from urllib.parse import urlsplit

REAI_ROOT = Path(__file__).resolve().parents[1]
PULSE_SHELL_PARTS = ("masthead", "controls", "wire", "reader")
PULSE_LOCALES = {
    "en": {
        "language": "en", "label": "Market Pulse", "page_title": "Casamigo · Market Pulse preview",
        "noscript": 'Enable JavaScript to filter market observations. <a href="{csv}">Download the market data CSV</a>.'
    },
    "es": {
        "language": "es", "label": "Pulso del mercado", "page_title": "Casamigo · Vista previa de Pulso del mercado",
        "noscript": 'Activa JavaScript para filtrar las observaciones del mercado. <a href="{csv}">Descargar los datos del mercado en CSV</a>.'
    },
}


def compose_pulse_shell(locale="en"):
    """Compose a complete, localized Pulse shell from the Webflow CMS fragments."""
    if locale not in PULSE_LOCALES:
        raise ValueError("Pulse locale must be 'en' or 'es'")
    fragments = []
    for part in PULSE_SHELL_PARTS:
        path = REAI_ROOT / "webflow" / f"pulse_shell_{part}_{locale}.html"
        source = path.read_text(encoding="utf-8")
        if len(source.encode("utf-8")) >= 3500:
            raise ValueError(f"Pulse CMS fragment exceeds 3.5 KB: {path.name}")
        if "<script" in source.lower() or "<style" in source.lower():
            raise ValueError(f"Pulse CMS fragment must not contain script/style tags: {path.name}")
        fragments.append(source.strip())
    masthead, controls, wire, reader = fragments
    desk_label = "Live development stories and selected document" if locale == "en" else "Historias de desarrollo y documento seleccionado"
    return (
        '<div class="pulse-terminal" data-pulse-terminal>'
        + masthead
        + '<div class="pulse-terminal-grid">'
        + controls
        + f'<section class="pulse-news-desk" aria-label="{desk_label}">'
        + wire + reader
        + "</section></div></div>"
    )


def render_pulse_shell_root(locale="en", *, data_source="pulse.json", news_source="/api/news/feed", csv_url="pulse.csv"):
    """Render the root wrapper around a localized shell for an embed or preview page."""
    if locale not in PULSE_LOCALES:
        raise ValueError("Pulse locale must be 'en' or 'es'")
    copy = PULSE_LOCALES[locale]
    aria_label = html.escape(copy["label"], quote=True)
    language = html.escape(copy["language"], quote=True)
    source = html.escape(str(data_source), quote=True)
    feed = html.escape(str(news_source), quote=True)
    csv = html.escape(str(csv_url), quote=True)
    no_script = copy["noscript"].format(csv=csv)
    return (
        f'<main class="pulse-terminal-root" data-casamigo-pulse data-source="{source}" '
        f'data-news-source="{feed}" lang="{language}" aria-label="{aria_label}">'
        + compose_pulse_shell(locale)
        + f'<noscript>{no_script}</noscript></main>'
    )


def render_dashboard_page(locale="en", *, public_base=None):
    """Render the standalone preview document with the requested localized shell."""
    if public_base:
        url = urlsplit(public_base)
        if url.scheme != "https" or not url.netloc or url.query or url.fragment or url.username or url.password:
            raise ValueError("public_base must be an HTTPS release-directory URL without credentials/query/fragment")
        base = public_base.rstrip("/") + "/"
    else:
        base = "./"
    template = (REAI_ROOT / "webflow" / "pulse_dashboard.html").read_text(encoding="utf-8")
    root = render_pulse_shell_root(locale, data_source=base + "pulse.json", csv_url=base + "pulse.csv")
    replacements = {
        "{{PULSE_HTML_LANGUAGE}}": html.escape(PULSE_LOCALES[locale]["language"], quote=True),
        "{{PULSE_DOCUMENT_TITLE}}": html.escape(PULSE_LOCALES[locale]["page_title"]),
        "{{PULSE_CSS_URL}}": html.escape(base + "pulse_dashboard.css", quote=True),
        "{{PULSE_SHELL_ROOT}}": root,
        "{{PULSE_SCRIPT_URL}}": html.escape(base + "pulse_dashboard.js", quote=True),
    }
    for token, value in replacements.items():
        template = template.replace(token, value)
    if "{{PULSE_" in template:
        raise ValueError("Pulse preview template contains an unresolved placeholder")
    return template


def build_release(output, *, mcp_root=Path("/MCP"), db_path=Path("/MCP/data/mcp_catalog.db"),
                  public_base=None, as_of=None, days=7, freshness_days=90, min_observations=3):
    sys.path.insert(0, str(mcp_root))
    from mcp_server.pulse import build_pulse, to_csv, write_json

    output = Path(output).resolve()
    if output.exists():
        raise FileExistsError("Use a new release directory; existing releases are preserved")
    if public_base:
        url = urlsplit(public_base)
        if url.scheme != "https" or not url.netloc or url.query or url.fragment or url.username or url.password:
            raise ValueError("public_base must be an HTTPS release-directory URL without credentials/query/fragment")
    payload = build_pulse(db_path, as_of=as_of, days=days,
                          freshness_days=freshness_days, min_observations=min_observations)
    # Construct everything beside the destination; rename only a complete bundle.
    with tempfile.TemporaryDirectory(prefix=".pulse-build-", dir=output.parent) as temp:
        staging = Path(temp) / "release"
        staging.mkdir()
        write_json(payload, staging / "pulse.json")
        (staging / "pulse.csv").write_text(to_csv(payload), encoding="utf-8")
        for source, target in [("pulse_dashboard.js", "pulse_dashboard.js"),
                               ("pulse_dashboard.css", "pulse_dashboard.css"),
                               ("listing_news.js", "listing_news.js"),
                               ("listing_news.css", "listing_news.css"),
                               ("home_market_desk.js", "home_market_desk.js"),
                               ("home_market_desk.css", "home_market_desk.css")]:
            shutil.copyfile(REAI_ROOT / "webflow" / source, staging / target)
        base_url = public_base.rstrip("/") + "/" if public_base else "./"
        base = html.escape(base_url, quote=True)
        (staging / "index.html").write_text(render_dashboard_page("en", public_base=public_base), encoding="utf-8")
        embed = (f'<link rel="stylesheet" href="{base}pulse_dashboard.css">\n'
                 + render_pulse_shell_root("en", data_source=base_url + "pulse.json", csv_url=base_url + "pulse.csv")
                 + f'\n<script src="{base}pulse_dashboard.js" defer></script>\n')
        (staging / "webflow-embed.html").write_text(embed, encoding="utf-8")
        cms_fragments = []
        for locale in PULSE_LOCALES:
            for part in PULSE_SHELL_PARTS:
                name = f"pulse_shell_{part}_{locale}.html"
                shutil.copyfile(REAI_ROOT / "webflow" / name, staging / name)
                cms_fragments.append(name)
        (staging / "manifest.json").write_text(json.dumps({"schema_version": 1, "as_of": payload["as_of"],
            "public_base": public_base, "webflow_ready": bool(public_base),
            "files": ["index.html", "pulse.json", "pulse.csv", "pulse_dashboard.js", "pulse_dashboard.css", "listing_news.js", "listing_news.css", "home_market_desk.js", "home_market_desk.css", "webflow-embed.html", *cms_fragments]}, indent=2), encoding="utf-8")
        staging.rename(output)
    return payload


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="New directory under an existing staging parent")
    parser.add_argument("--mcp-root", type=Path, default=Path("/MCP"))
    parser.add_argument("--db", type=Path, default=Path("/MCP/data/mcp_catalog.db"))
    parser.add_argument("--public-base", help="Future HTTPS release-directory URL; does not upload anything")
    parser.add_argument("--as-of")
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--freshness-days", type=int, default=90)
    parser.add_argument("--min-observations", type=int, default=3)
    args = parser.parse_args()
    payload = build_release(args.output, mcp_root=args.mcp_root, db_path=args.db,
        public_base=args.public_base, as_of=args.as_of, days=args.days,
        freshness_days=args.freshness_days, min_observations=args.min_observations)
    print(f"Built {args.output}: {len(payload['metrics'])} metric groups, {payload['coverage']['active_developments']} active developments")


if __name__ == "__main__":
    main()
