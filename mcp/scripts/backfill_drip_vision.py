"""Resume byte-deduplicated photo review. Explicit --apply required."""
import argparse
import json
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mcp_server import db, drip_vision


def _report_progress(conn, *, attempts, holds, pending):
    usage = conn.execute("""SELECT count(*),sum(list_cost),sum(list_cost IS NULL)
        FROM model_calls WHERE purpose='drip_vision'""").fetchone()
    print(json.dumps(dict(processed=attempts, attempts=attempts, holds=holds,
                          pending_at_start=pending, calls=usage[0],
                          list_usd=usage[1], unpriced=usage[2])), flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    if args.limit is not None and args.limit < 0:
        parser.error("--limit must be non-negative")
    if db._running_under_tests():
        raise RuntimeError("Not available in tests")
    conn = db.get_conn()
    eligible = """d.mime_type LIKE 'image/%' AND d.publicly_shareable=1
        AND lower(trim(coalesce(d.relevance,''))) NOT IN ('review','mismatch')"""
    if not args.apply:
        print(conn.execute("SELECT count(*) FROM documents d WHERE " + eligible).fetchone()[0])
        return
    drip_vision.initialize(conn)
    rows = conn.execute(f"""WITH pending AS (
        SELECT d.*,row_number() OVER (PARTITION BY dev_slug ORDER BY
            CASE WHEN caption_category IN ('showroom','render','exterior') THEN 0 ELSE 1 END,
            d.id) AS priority FROM documents d LEFT JOIN drip_image_sources s
            ON s.document_id=d.id AND s.source_md5 IS d.md5
        WHERE {eligible} AND s.document_id IS NULL)
        SELECT * FROM pending ORDER BY priority,dev_slug""").fetchall()
    failures = 0
    attempts = holds = 0
    last_report = (None, None)
    for doc in rows:
        if args.limit is not None and attempts >= args.limit:
            break
        attempts += 1
        try:
            result = drip_vision.process(doc)
            if result is False:
                holds += 1
                attempts -= 1
                continue
            failures = 0
        except drip_vision.InconsistentFlags:
            logging.warning("Inconsistent flags; deferred document %s", doc["id"])
            failures = 0
        except Exception:
            logging.exception("Review deferred: document %s", doc["id"])
            failures += 1
            if failures >= 3:
                raise
        if attempts and attempts % 25 == 0:
            _report_progress(conn, attempts=attempts, holds=holds, pending=len(rows))
            last_report = (attempts, holds)
    if (attempts, holds) != last_report:
        _report_progress(conn, attempts=attempts, holds=holds, pending=len(rows))


if __name__ == "__main__":
    main()
