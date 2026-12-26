"""Daily report of what was pushed to every ingestion site (Susi, Atlas).

Read-only: reads each site's drip report for the day, the delivery ledger and
the model-call ledger, and writes data/reports/daily-delivery-<date>.md.
Usage: daily_delivery_report.py [--date YYYY-MM-DD]
"""
from __future__ import annotations

import argparse
import collections
import json
import sqlite3
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPORTS = ROOT / "data" / "reports"
DB = ROOT / "data" / "mcp_catalog.db"
SITES = ("susimacdonald", "costa-atlas-824e")


def _site_section(site: str, day: str, conn) -> list[str]:
    path = REPORTS / f"drip-{site}-{day}.json"
    lines = [f"## {site}", ""]
    ledger = conn.execute(
        "SELECT external_id, revision FROM ingestion_revisions "
        "WHERE site_id=? AND substr(recorded_at,1,10)=? ORDER BY recorded_at",
        (site, day)).fetchall()
    if not path.exists():
        lines += ["No drip report today (the run did not happen or did not finish).", ""]
    else:
        report = json.loads(path.read_text())
        items = report.get("items") or []
        by = collections.defaultdict(list)
        for item in items:
            by[item.get("outcome") or "?"].append(item)
        counts = report.get("counts", {}).get("total", {})
        lines.append(
            f"Candidates {counts.get('candidates', 0)}, picked {counts.get('selected', 0)}, "
            f"sent {counts.get('sent', 0)}."
            + (" The run stopped at its time budget." if report.get("selection_budget_spent") else ""))
        lines.append("")
        sent = [i for i in items if i.get("outcome") == "sent" or i.get("sent")]
        if sent:
            lines.append("**Pushed:**")
            for item in sent:
                extra = ""
                if site == "susimacdonald":
                    live = item.get("live_check")
                    extra = f" — live check: {live.get('ok') if isinstance(live, dict) else live}"
                lines.append(f"- {item['slug']} ({item.get('class')}, revision {item.get('revision')}){extra}")
            lines.append("")
        held = [i for i in items if i not in sent]
        if held:
            lines.append("**Not pushed:**")
            for item in held:
                reason = item.get("held_reason") or "; ".join(map(str, item.get("warnings") or [])) or ""
                lines.append(f"- {item['slug']}: {item.get('outcome')} {reason[:160]}".rstrip())
            lines.append("")
        for key, label in (("skipped_held", "Skipped, still held unchanged"),
                           ("preview_held", "Held before preview")):
            values = report.get(key) or []
            if values:
                names = [v if isinstance(v, str) else f"{v.get('slug')} ({v.get('reason')})" for v in values]
                lines += [f"{label}: {', '.join(names)}", ""]
    lines.append(f"Ledger revisions recorded today: {len(ledger)}"
                 + (f" ({', '.join(r[0] for r in ledger[:40])}{' …' if len(ledger) > 40 else ''})" if ledger else ""))
    lines.append("")
    return lines


def build(day: str) -> Path:
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=60)
    lines = [f"# Delivery report {day}", ""]
    for site in SITES:
        lines += _site_section(site, day, conn)
    spend = conn.execute(
        "SELECT coalesce(purpose,'?'), count(*), round(sum(list_cost),2) FROM model_calls "
        "WHERE substr(called_at,1,10)=? GROUP BY 1 ORDER BY 3 DESC", (day,)).fetchall()
    total = sum(r[2] or 0 for r in spend)
    lines += [f"## Spend: ${total:.2f}", ""]
    lines += [f"- {p}: {n} calls, ${c or 0:.2f}" for p, n, c in spend]
    out = REPORTS / f"daily-delivery-{day}.md"
    out.write_text("\n".join(lines) + "\n")
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", default=date.today().isoformat())
    print(build(parser.parse_args().date))
