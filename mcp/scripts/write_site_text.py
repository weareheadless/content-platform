#!/usr/bin/env python3
"""Write or inspect frozen per-site listing text."""
import argparse
import json
from mcp_server import db, ingestion_projection, site_text


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--site", required=True)
    parser.add_argument("--slugs", required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    db.init_db()
    conn = db.get_conn()
    before = conn.execute(
        "SELECT coalesce(max(id),0) FROM model_calls"
    ).fetchone()[0]
    for slug in filter(None, (item.strip() for item in args.slugs.split(","))):
        projected = ingestion_projection.project_listing(slug, 1)
        facts = projected["item"]["facts"]
        name = db.get_development(slug)["name"]
        subset = site_text.text_facts(facts)
        digest = site_text.input_hash(name, subset, site_text.load_brief(args.site))
        if args.dry_run:
            exists = site_text.frozen_site_text(slug, name, facts, args.site, conn=conn) is not None
            print(f"{slug}: dry-run hash={digest} frozen={'yes' if exists else 'no'} facts={json.dumps(subset, ensure_ascii=False)}")
        else:
            result = site_text.write_site_text(slug, name, facts, args.site, conn=conn)
            status = "reused" if result["reused"] else "written" if result["copy"] else "failed"
            print(f"{slug}: {status}" + (f" findings={json.dumps(result['findings'], ensure_ascii=False)}" if result["findings"] else ""))
    rows = conn.execute(
        "SELECT count(*), coalesce(sum(list_cost),0) FROM model_calls "
        "WHERE purpose='site_text' AND id>?", (before,)
    ).fetchone()
    count, cost = rows[0], rows[1]
    print(f"model_calls: {count}; list_cost sum: {cost}")


if __name__ == "__main__":
    main()
