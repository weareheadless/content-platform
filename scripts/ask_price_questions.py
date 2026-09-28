#!/usr/bin/env python3
"""
The whole extraction in one function: send a price list to the LLM and ask
THREE questions — (1) price range, (2) price per square meter per unit type,
(3) minimum and maximum unit surface in square meters.

Usage:
  python3 scripts/ask_price_questions.py [SLUG ...]     (default: zonna aak aflora agualuna)
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import config, db  # noqa: E402
from mcp_server.price_sqm import _bounded_text, _call_llm_json, PRICE_DATA_PROMPT  # noqa: E402


def ask_one(dev: dict) -> None:
    slug = dev["slug"]
    for doc in db.get_documents(slug):
        if doc.get("doc_type") != "price_list":
            continue
        tp = doc.get("text_path")
        if not tp or not Path(tp).exists():
            continue
        text = Path(tp).read_text(encoding="utf-8", errors="ignore").strip()
        if len(text) < 50:
            print(f"[{slug}] SKIP (text too short): {doc.get('drive_name')[:40]}")
            continue
        prompt = PRICE_DATA_PROMPT.format(dev_name=dev.get("name") or slug, text=_bounded_text(text))
        result = _call_llm_json(prompt)
        print(f"[{slug}] {doc.get('drive_name')[:45]}")
        if result:
            print("   ", json.dumps(result, ensure_ascii=False)[:600])
        else:
            print("    NO RESULT (LLM failed)")


def main():
    parser = argparse.ArgumentParser(description="Ask the LLM 3 questions per price list")
    parser.add_argument("slugs", nargs="*", default=["zonna", "aak", "aflora", "agualuna"])
    args = parser.parse_args()

    config.ensure_dirs()
    db.init_db()
    for s in args.slugs:
        dev = db.get_development(s)
        if dev:
            ask_one(dev)
        else:
            print(f"not found: {s}")


if __name__ == "__main__":
    main()
