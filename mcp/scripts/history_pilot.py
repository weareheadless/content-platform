#!/usr/bin/env python3
"""Bounded, read-only historical price trend pilot."""
import base64
import csv
import io
import json
import sqlite3
import sys
from pathlib import Path

from PIL import Image

from mcp_server import llm_chain
from mcp_server.extractor import extract_text_fitz, extract_text_layout
from mcp_server.history_trend import check_numbers, metrics, parse_reading

ROOT = Path(__file__).resolve().parents[1]
SLUGS = ["kokoon-bohemio", "icht", "adhonai", "attha-holistika", "casa-makram",
         "hygge", "bodhi", "endemico-kukulcan", "itza-selva", "akua-reserve"]
PROMPT = """Read this one development document and return JSON only:
{"scope":"whole project | the short printed name of the tower, phase or building it covers (e.g. Torre A, Fase 2); never a description","currency":"USD|MXN|null","types":[{"unit_type":"studio|1_bed|2_bed|3_bed|4_bed|penthouse|villa|townhouse|lot|unknown","price_min":n|null,"price_max":n|null,"area_min_m2":n|null,"area_max_m2":n|null}],"units_printed":n|null,"sold":n|null,"reserved":n|null,"available":n|null,"status_basis":"stated|colour_only|not_stated","unclear":"short note or null"}
Residential only. units_printed is the number of residential units the list shows (any status). Report per-type min/max and counts exactly as printed. Use null when absent or unclear. Never infer a status from colour; mark colour_only. No unit-by-unit output."""


def image_data(path):
    with Image.open(path) as im:
        im.thumbnail((1600, 1600))
        out = io.BytesIO()
        im.convert("RGB").save(out, "JPEG", quality=82)
    return "data:image/jpeg;base64," + base64.b64encode(out.getvalue()).decode()


def pptx_text(path):
    """Slide text in slide order; a pptx is a zip, never send its bytes."""
    import re
    import zipfile
    from xml.etree import ElementTree
    ns = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
    with zipfile.ZipFile(path) as z:
        names = sorted((n for n in z.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
                       key=lambda n: int(re.search(r"(\d+)\.xml$", n).group(1)))
        slides = []
        for i, name in enumerate(names, 1):
            root = ElementTree.fromstring(z.read(name))
            rows = [" ".join(t.text or "" for t in p.iter(ns + "t")).strip()
                    for p in root.iter(ns + "p")]
            slides.append(f"--- slide {i}\n" + "\n".join(r for r in rows if r))
    return "\n".join(slides)


def read_file(row):
    path = Path(row["path"])
    ext = path.suffix.lower()
    text = None
    content = [{"type": "text", "text": PROMPT}]
    if ext == ".pdf":
        try:
            text = extract_text_layout(path, max_pages=8)
        except Exception:
            text = extract_text_fitz(path, max_pages=8)
        if len(text or "") >= 200:
            content.append({"type": "text", "text": text})
        else:
            import fitz
            doc = fitz.open(path)
            for page in list(doc)[:3]:
                pix = page.get_pixmap(matrix=fitz.Matrix(1.3, 1.3), alpha=False)
                uri = "data:image/jpeg;base64," + base64.b64encode(pix.tobytes("jpeg")).decode()
                content.append({"type": "image_url", "image_url": {"url": uri}})
            doc.close()
            text = None
    elif ext in (".jpg", ".jpeg", ".webp"):
        content.append({"type": "image_url", "image_url": {"url": image_data(path)}})
    elif ext == ".pptx":
        text = pptx_text(path)
        content.append({"type": "text", "text": text})
    else:
        text = path.read_text(errors="replace")
        content.append({"type": "text", "text": text})
    providers = llm_chain.chain(order=["opencode"])
    if len(providers) != 1 or providers[0].name != "opencode":
        raise RuntimeError("Expected exactly one opencode provider")
    result, _ = llm_chain.chat(messages=[{"role": "user", "content": content}],
        payload={"temperature": 0, "max_tokens": 3000, "thinking": {"type": "disabled"},
                 "response_format": {"type": "json_object"}},
        providers=providers, purpose="history_trend", ref=row["md5"], dev_slug=row["slug"])
    return check_numbers(json.loads(llm_chain.content_of(result)), text)


def existing_reading(row):
    """Translate the catalog's stored range/unit shape into the trend schema."""
    units = parse_reading(row["units_json"])
    ranges = parse_reading(row["type_ranges_json"])
    types = []
    for kind, value in (ranges.get("types") or {}).items():
        types.append({"unit_type": kind, "price_min": value.get("min_price"),
                      "price_max": value.get("max_price"),
                      "area_min_m2": value.get("size_min_m2"),
                      "area_max_m2": value.get("size_max_m2")})
    counts = {k: None for k in ("sold", "reserved", "available")}
    if isinstance(units, list):
        for unit in units:
            status = (unit.get("status") or "").lower()
            if status in counts:
                counts[status] = (counts[status] or 0) + 1
    return {"scope": ranges.get("scope"), "currency": row["currency"], "types": types, "units_printed": len(units) if isinstance(units, list) else None,
            **counts, "status_basis": "stated" if any(v is not None for v in counts.values()) else "not_stated"}


CACHE = ROOT / "data/reports/history-readings.jsonl"


def cached():
    if not CACHE.exists():
        return {}
    return {json.loads(l)["md5"]: json.loads(l)["reading"] for l in CACHE.open() if l.strip()}


def remember(md5, reading):
    with CACHE.open("a") as f:
        f.write(json.dumps({"md5": md5, "reading": reading}, ensure_ascii=False) + "\n")


def prefetch(slugs, max_calls, workers=4):
    """Read every unread list of `slugs` into the cache, in parallel, capped."""
    import threading
    from concurrent.futures import ThreadPoolExecutor
    cache = cached()
    inventory = list(csv.DictReader((ROOT / "data/reports/history-inventory-20261222.csv").open()))
    todo, seen = [], set(cache)
    for row in inventory:
        path = Path(row["path"])
        if row["slug"] in slugs and row["md5"] not in seen and path.is_file() and path.stat().st_size > 0:
            seen.add(row["md5"])
            todo.append(row)
    todo = todo[:max_calls]
    lock = threading.Lock()
    done = {"ok": 0, "failed": 0}

    def one(row):
        try:
            reading = read_file(row)
        except Exception as exc:
            with lock:
                done["failed"] += 1
            print(f"failed {row['slug']} {row['md5']}: {type(exc).__name__}: {exc}"[:300], flush=True)
            return
        with lock:
            remember(row["md5"], reading)
            done["ok"] += 1
            if (done["ok"] + done["failed"]) % 50 == 0:
                print(f"progress {done['ok'] + done['failed']}/{len(todo)}", flush=True)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(one, todo))
    print(f"prefetch: {len(todo)} to read, {done['ok']} read, {done['failed']} failed", flush=True)


def run(slugs=None, name="history-pilot-20261222", max_calls=80):
    SLUGS = slugs or globals()["SLUGS"]
    cache = cached()
    inventory = list(csv.DictReader((ROOT / "data/reports/history-inventory-20261222.csv").open()))
    inventory = [r for r in inventory if r["slug"] in SLUGS]
    db = sqlite3.connect(f"file:{ROOT / 'data/mcp_catalog.db'}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    before_calls = db.execute("SELECT count(*) FROM model_calls WHERE purpose='history_trend'").fetchone()[0]
    output = []
    for slug in SLUGS:
        points, unclear, dropped = [], [], []
        for row in inventory:
            if row["slug"] != slug:
                continue
            if row["md5"] in {p["md5"] for p in points}:
                continue
            # One read method for every point of a series: the trend read.
            # The granular reader's unit table serves the listing, not the trend.
            if row["md5"] in cache:
                reading = cache[row["md5"]]
            else:
                path = Path(row["path"])
                if not path.is_file() or path.stat().st_size == 0:
                    reading = {"types": [], "currency": None, "units_printed": None,
                               "sold": None, "reserved": None, "available": None,
                               "status_basis": "not_stated",
                               "unclear": "source file missing or empty"}
                    points.append({"md5": row["md5"], "date": row["detected"],
                        "basis": "current" if row["current"].lower() == "true" else "detected",
                        **reading, "dropped": []})
                    unclear.append(reading["unclear"])
                    continue
                calls = db.execute("SELECT count(*) FROM model_calls WHERE purpose='history_trend'").fetchone()[0] - before_calls
                if max_calls == 0:
                    # Aggregation after a prefetch: an unread list is a gap, not a call.
                    reading = {"types": [], "currency": None, "units_printed": None,
                               "sold": None, "reserved": None, "available": None,
                               "status_basis": "not_stated", "unclear": "not read in prefetch"}
                    points.append({"md5": row["md5"], "date": row["detected"],
                        "basis": "current" if row["current"].lower() == "true" else "detected",
                        **reading, "dropped": []})
                    continue
                if calls >= max_calls:
                    raise RuntimeError(f"{max_calls} model-call hard cap reached; stopping")
                try:
                    reading = read_file(dict(row, slug=slug))
                    remember(row["md5"], reading)
                except Exception as exc:
                    reading = {"types": [], "currency": None, "units_printed": None,
                               "sold": None, "reserved": None, "available": None,
                               "status_basis": "not_stated", "unclear": f"read failed: {type(exc).__name__}: {exc}"}
            points.append({"md5": row["md5"], "date": row["detected"],
                "basis": "current" if row["current"].lower() == "true" else "detected",
                "scope": reading.get("scope"), "currency": reading.get("currency"), "types": reading.get("types", []),
                "units_printed": reading.get("units_printed"), "sold": reading.get("sold"),
                "reserved": reading.get("reserved"), "available": reading.get("available"),
                "status_basis": reading.get("status_basis"),
                "unclear": reading.get("unclear"), "dropped": reading.get("dropped", []),
                "unverified_image": reading.get("unverified_image", False)})
            if reading.get("unclear"): unclear.append(reading["unclear"])
            dropped.extend(reading.get("dropped", []))
        result = metrics(points)
        output.append({"slug": slug, **result, "unclear": unclear, "dropped": dropped})
    dest = ROOT / "data/reports"
    with (dest / f"{name}.jsonl").open("w") as f:
        for item in output: f.write(json.dumps(item, ensure_ascii=False) + "\n")
    calls = db.execute("SELECT count(*) FROM model_calls WHERE purpose='history_trend'").fetchone()[0] - before_calls
    successful = db.execute("SELECT count(*) FROM model_calls WHERE purpose='history_trend' AND ok=1").fetchone()[0]
    cost = db.execute("SELECT coalesce(sum(list_cost),0) FROM model_calls WHERE purpose='history_trend'").fetchone()[0]
    lines = ["# Historical trend pilot", "", "| Development | Series | Dated points (sold / units, share) | Sold per month | Price change (from-price) |",
             "|---|---|---|---|---|"]
    for item in output:
        for key, ser in item["series"].items():
            pts = [p for p in ser["points"] if p.get("types") or p.get("sold") is not None]
            if not pts:
                continue
            dates = "; ".join(f"{p['date']}: " + (f"{p['sold']}/{p.get('units_printed') or '?'} ({p['sold_share']:.0%})" if p["sold_share"] is not None else "no share") for p in pts)
            vel = "; ".join(f"{v['from']}→{v['to']}: " + (f"{v['velocity']:.1f}" if v["velocity"] is not None else "inconsistent") for v in ser["velocity"]) or "—"
            prices = "; ".join(f"{k} {v['change_pct']:+.0f}%" for k, v in ser["price_change_by_type"].items()) or "—"
            lines.append(f"| {item['slug']} | {key} | {dates} | {vel} | {prices} |")
    lines += ["", f"Model calls: {calls}; successful: {successful}; list_cost sum: {cost}"]
    (dest / f"{name}.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    import argparse
    import collections
    parser = argparse.ArgumentParser()
    parser.add_argument("--all", action="store_true",
                        help="every development with 3+ lists in the inventory")
    parser.add_argument("--max-calls", type=int, default=80)
    parser.add_argument("--store", action="store_true",
                        help="record the cached reads in history_readings (no model calls)")
    args = parser.parse_args()
    if args.store:
        from mcp_server import db as catalog_db
        from mcp_server.history_trend import store_readings
        catalog_db.init_db()
        inv = list(csv.DictReader((ROOT / "data/reports/history-inventory-20261222.csv").open()))
        print("stored", store_readings(catalog_db.get_conn(), inv, cached()))
        raise SystemExit(0)
    if args.all:
        inv = list(csv.DictReader((ROOT / "data/reports/history-inventory-20261222.csv").open()))
        counts = collections.Counter(r["slug"] for r in inv)
        chosen = sorted(s for s, n in counts.items() if n >= 3)
        prefetch(set(chosen), args.max_calls)
        run(chosen, name="history-backfill-20261222", max_calls=0)
    else:
        run(max_calls=args.max_calls)
