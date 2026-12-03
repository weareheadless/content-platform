# -*- coding: utf-8 -*-
"""Build the developer entities and report what research must fill.

Run with `--apply` to write. Without it, it only reports.

    python scripts/build_developers.py            # report
    python scripts/build_developers.py --apply    # write entities
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mcp_server import db, developer_entity as developer  # noqa: E402


def research_gaps(records: list[dict], missing: list[str]) -> dict:
    """What a sourced research pass should fill, and why it is needed.

    Split by what the gap blocks, because they are not the same job:

    - an unnamed development has no developer *at all*, so it cannot appear on a
      developer page or be grouped with its siblings;
    - a named developer with no `experience_years` or `completed_projects` has an
      identity but no history, so the entity exists and reads as empty.

    Nothing here claims a fact. It only says what is unknown, so research can be
    measured against it rather than run open-ended.
    """
    unnamed = [{"slug": slug} for slug in missing]
    thin = []
    for record in records:
        evidence = record.get("evidence") or {}
        if evidence.get("experience_years") and evidence.get("completed_projects"):
            continue
        thin.append({
            "developer": record["slug"],
            "name": record["name"],
            "has_history": bool(evidence.get("completed_projects")),
            "has_experience_years": bool(evidence.get("experience_years")),
        })
    return {
        "unnamed_developments": len(unnamed),
        "developers_without_history": len(thin),
        "unnamed_sample": [row["slug"] for row in unnamed[:20]],
        "thin": thin,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="write the entities")
    parser.add_argument("--json", action="store_true", help="print the full report")
    args = parser.parse_args()

    db.init_db()
    db.backfill_developer_columns()
    result = developer.rebuild(apply=args.apply, logger=lambda message: print(message, file=sys.stderr))
    gaps = research_gaps(result["records"], result["missing"])

    if args.json:
        print(json.dumps({"result": {k: v for k, v in result.items() if k != "records"},
                          "gaps": gaps}, indent=2, ensure_ascii=False))
    else:
        print(f"developments       : {result['developments']}")
        print(f"named by a document : {result['named']}")
        print(f"developers          : {result['developers']}")
        print(f"no developer named  : {gaps['unnamed_developments']}")
        print(f"without any history : {gaps['developers_without_history']}")
        sample = ", ".join(gaps["unnamed_sample"][:8])
        if sample:
            print(f"unnamed sample      : {sample}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
