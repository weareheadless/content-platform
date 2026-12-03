# -*- coding: utf-8 -*-
"""Read every developer CV in the corpus into the developer entities.

Reports first, writes only with `--apply`. Idempotent: a document already read at
the current prompt version is skipped unless `--refresh` is given, so this can be
re-run after adding CVs without paying for the whole corpus again.

    python scripts/read_developer_cvs.py                # report only
    python scripts/read_developer_cvs.py --apply        # read and store
    python scripts/read_developer_cvs.py --apply --limit 20

Every run ends with a coverage line per outcome, because a stage that reports only
its successes is how 700 silent gaps happened.
"""
from __future__ import annotations

import argparse
import collections
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mcp_server import db, developer_cv, developer_entity  # noqa: E402


def cv_documents(*, refresh: bool = False, limit: int | None = None) -> list[dict]:
    """Every readable developer profile that has not been read yet."""
    rows = db.get_conn().execute(
        """SELECT dev_slug, drive_file_id, drive_name, text_path, text_chars
           FROM documents
           WHERE doc_type='developer_profile' AND text_chars > 200
           ORDER BY text_chars DESC""",
    ).fetchall()
    documents = [dict(row) for row in rows]
    if not refresh:
        read = {
            str(row["drive_file_id"])
            for row in db.get_conn().execute(
                "SELECT drive_file_id FROM developer_cv_reads WHERE prompt_version=?",
                (developer_cv.PROMPT_VERSION,))
        }
        documents = [doc for doc in documents if str(doc["drive_file_id"]) not in read]
    return documents[:limit] if limit else documents


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="read and store")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--refresh", action="store_true", help="re-read already-read CVs")
    args = parser.parse_args()

    db.init_db()
    db.backfill_developer_columns()

    documents = cv_documents(refresh=args.refresh, limit=args.limit)
    outcomes: collections.Counter = collections.Counter()
    read: list[dict] = []

    for document in documents:
        slug = str(document["dev_slug"])
        name = str(document["drive_name"])
        try:
            result = developer_cv.read_document(slug, {**document, "dev_slug": slug})
        except developer_cv.DeveloperCVError as error:
            outcomes["refused"] += 1
            print(f"  refused  {slug:32s} {str(error)[:110]}", file=sys.stderr)
            continue
        except Exception as error:  # noqa: BLE001 - one bad CV must not stop the run
            outcomes["failed"] += 1
            print(f"  failed   {slug:32s} {type(error).__name__}: {str(error)[:100]}",
                  file=sys.stderr)
            continue
        if not result:
            outcomes["not_a_developer_cv"] += 1
            continue
        outcomes["read"] += 1
        read.append(result)
        if result.get("company_name"):
            outcomes["named"] += 1
        if result.get("completed_projects"):
            outcomes["with_projects"] += 1
        if args.apply:
            db.save_developer_cv_read(
                dev_slug=slug,
                drive_file_id=str(document["drive_file_id"]),
                document_name=name,
                payload=result,
                prompt_version=developer_cv.PROMPT_VERSION,
            )

    if args.apply and read:
        entities = developer_entity.rebuild_from_cv_reads(apply=True)
        print(f"  developer entities from CVs: {entities['developers']} "
              f"({entities['created']} new)")

    print()
    print(f"documents considered : {len(documents)}")
    for outcome in ("read", "named", "with_projects", "not_a_developer_cv",
                    "refused", "failed"):
        print(f"  {outcome:20s}: {outcomes.get(outcome, 0)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
