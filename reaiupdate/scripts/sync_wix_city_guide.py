#!/usr/bin/env python3
"""Preview or update one existing Wix City Guide from grounded city research.

Safe by default: the CLI performs a live Wix schema/item read and prints a
content preview (generating and caching editorial copy when needed), but writes
to Wix only with ``--apply``. It never changes title/pageSlug identity fields.

Two writers, one report:

* the default path is the in-repo writer: it generates the guide from the
  grounded city research packet, reviews it, translates it and stages both
  locales. This is what the weekly wrapper runs;
* ``--editorial`` asks the editorial service instead (one ``guide`` generation,
  plus one ``translation`` with ``--spanish``) and hands the documents to the
  Wix adapter, which only renders and delivers them. It is an explicit flag
  until the host has the service credentials and a proof run; see
  ``docs/editorial-city-guides.md``.

Either way ``--apply``, ``--spanish``, ``--publish-site``, the dry run and the
``--report`` JSON keep their meaning, so the health monitor reads one shape.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from datetime import datetime, timezone
import copy

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT.parent))
MCP_ROOT = Path("/MCP")
if MCP_ROOT.exists() and str(MCP_ROOT) not in sys.path:
    sys.path.insert(0, str(MCP_ROOT))

from reaiupdate.webflow.wix_city_guides import (  # noqa: E402
    DEFAULT_CITY_GUIDES_COLLECTION_ID,
    REQUIRED_CITIES,
    _city_key,
    _parse_date,
    publish_site,
    sync_existing_city_guide,
    sync_existing_city_guide_editorial,
)
from reaiupdate.scripts import editorial_city_guide_lane  # noqa: E402
from reaiupdate.scripts.monitor_city_brochures_weekly import (  # noqa: E402
    _merge_completed_recoveries,
    _read_json,
)
from reaiupdate.scripts.run_editorial_generation import LaneError  # noqa: E402


DEFAULT_PROVIDER_URL = "https://evidence.weareheadless.com"
DEFAULT_EDITORIAL_URL = "http://127.0.0.1:8790"


def _city_jobs(summary_path: Path, *, require_research: bool = True) -> list[dict]:
    """The cities this run covers, with current grounded research.

    ``require_research`` is the in-repo writer's gate: it writes from the packet,
    so a city without one cannot be written. The editorial path reads its
    evidence from the manifest, so the packet is only carried along for the
    report; a missing one is reported, not treated as a failed city.
    """
    summary = _read_json(summary_path)
    summary = _merge_completed_recoveries(summary_path, summary) if summary else {}
    rows = {_city_key(row.get("city") or row.get("slug")): row
            for row in summary.get("results") or [] if isinstance(row, dict)}
    jobs = []
    for city in REQUIRED_CITIES:
        row = rows.get(_city_key(city), {})
        research_path = Path(str(row.get("research_path") or
                             REPO_ROOT / "data" / f"{_city_key(city)}_city_research.json"))
        if not research_path.is_absolute():
            research_path = REPO_ROOT / research_path
        if not research_path.is_file():
            research_path = REPO_ROOT / "data" / f"{_city_key(city)}_city_research.json"
        if city == "Riviera Maya" and not research_path.is_file():
            if require_research:
                jobs.append({"city": city, "status": "failed", "error": "regional inputs pending"})
            else:
                jobs.append({"city": city, "research": None, "research_path": None,
                             "brief_status": row.get("status")})
            continue
        try:
            research = json.loads(research_path.read_text(encoding="utf-8"))
            if require_research:
                _check_research(city, research)
        except (OSError, ValueError, RuntimeError) as exc:
            if require_research:
                jobs.append({"city": city, "status": "failed",
                              "research_path": str(research_path),
                              "error": str(exc) if isinstance(exc, RuntimeError) else
                              f"research file unavailable: {type(exc).__name__}"})
                continue
            jobs.append({"city": city, "research": None, "research_path": None,
                         "brief_status": row.get("status")})
            continue
        jobs.append({"city": city, "research": research,
                     "research_path": str(research_path), "brief_status": row.get("status")})
    # Riviera Maya occurs before Playa in the required output order; construct
    # it after every mainland input has been loaded.
    regional = next(job for job in jobs if job["city"] == "Riviera Maya")
    if regional.get("status") and not (REPO_ROOT / "data" / "riviera-maya_city_research.json").is_file():
        try:
            regional.update(research=_regional_research(jobs),
                            research_path="regional synthesis of supplied mainland research")
            regional.pop("status", None)
            regional.pop("error", None)
        except RuntimeError as exc:
            regional["error"] = str(exc)
    return jobs


def _check_research(city, research):
    if not isinstance(research, dict):
        raise RuntimeError(f"{city}: research must be a JSON object")
    date = _parse_date(research.get("generated_at"))
    if (research.get("research_status") != "grounded" or _city_key(research.get("city_name")) != _city_key(city)
            or not date or not 0 <= (datetime.now(timezone.utc) - date).total_seconds() <= 8 * 86400):
        raise RuntimeError(f"{city}: grounded matching research from the current weekly window is required")


def _regional_research(jobs):
    names = ("Akumal", "Puerto Aventuras", "Puerto Morelos", "Tulum", "Playa del Carmen")
    available = {job["city"]: job.get("research") for job in jobs}
    if any(not available.get(name) for name in names):
        raise RuntimeError("Riviera Maya requires all five supplied mainland research packets")
    packets, sources, news = [], [], []
    for name in names:
        packet = copy.deepcopy(available[name])
        _check_research(name, packet)
        packets.append(packet)
        prefix = _city_key(name) + ":"
        for source in packet.get("sources") or []:
            if not isinstance(source, dict) or not source.get("internal_id"):
                continue
            source = copy.deepcopy(source)
            source["internal_id"] = prefix + source["internal_id"]
            sources.append(source)
        for item in packet.get("news") or []:
            if not isinstance(item, dict) or not item.get("internal_id"):
                continue
            item = copy.deepcopy(item)
            item["internal_id"] = prefix + item["internal_id"]
            item["source_ids"] = [prefix + sid for sid in item.get("source_ids") or []]
            news.append(item)
    return {"city_name": "Riviera Maya", "research_status": "grounded",
            "generated_at": min(p["generated_at"] for p in packets),
            "regional_packets": packets, "sources": sources, "news": news,
            "news_window_days": 30, "scope": "Regional synthesis; not new independent research"}


def _write_report_atomically(path: Path, report: dict) -> None:
    """Write the run report so a concurrent reader never sees partial JSON.

    The weekly monitor reads this file while the guide job may still be
    finishing, so the report is written to a sibling temp file and moved into
    place with ``os.replace`` (atomic on the same filesystem).
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle_fd, temporary = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp",
    )
    try:
        with os.fdopen(handle_fd, "w", encoding="utf-8") as handle:
            json.dump(report, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _editorial_stage(args, job):
    """Compose, generate and read back one city's artifact pair."""
    if args.preview_post:
        return editorial_city_guide_lane.editorial_city_guide_preview(
            job["city"],
            post_id=args.preview_post,
            editorial_url=args.editorial_url,
            editorial_token=os.getenv("EDITORIAL_TOKEN", ""),
            spanish_post_id=args.preview_translation_post,
        )
    return editorial_city_guide_lane.editorial_city_guide(
        job["city"],
        tenant=args.tenant,
        project=args.project or os.getenv("CRAWLSEO_PROJECT_ID", ""),
        provider_url=args.provider_url,
        provider_token=os.getenv("EVIDENCE_PROVIDER_TOKEN", ""),
        editorial_url=args.editorial_url,
        editorial_token=os.getenv("EDITORIAL_TOKEN", ""),
        spanish=bool(args.spanish),
        poll_seconds=args.poll_seconds,
        timeout_seconds=args.editorial_timeout_seconds,
    )


def _editorial_result(args, job):
    """The city result for one editorial generation, or a held/failed report.

    A held artifact stops here: the adapter is never called, so nothing is
    written for a city the service did not let through. A failed generation is
    the lane's failure and is reported as failed with its code, not as a hold.
    """
    staged = _editorial_stage(args, job)
    editorial = {
        "manifest": staged.get("manifest"),
        "pins": staged.get("pins"),
        "gaps": staged.get("gaps"),
        "passages": staged.get("passages"),
        "post_id": staged.get("post_id"),
        "translation_post_id": staged.get("translation_post_id"),
        "state": staged.get("state"),
        "outcome": staged.get("outcome"),
    }
    if staged.get("status") in {"held", "failed"}:
        return {"city": job["city"], "status": staged["status"], "verified": False,
                "code": staged.get("code", ""),
                "error": staged.get("error") or
                f"the editorial service {staged['status']} this guide; nothing was written",
                "research_path": job.get("research_path"),
                "brief_status": job.get("brief_status"),
                "editorial": editorial}
    translation = staged.get("translation") or None
    result = sync_existing_city_guide_editorial(
        job["city"], staged["guide"]["document"],
        sources=staged["guide"]["sources"],
        translation=(translation or {}).get("document"),
        dry_run=not args.apply,
        collection_id=args.collection_id,
        effective_date=(staged.get("manifest") or {}).get("createdAt"),
    )
    result["editorial"] = {
        **editorial,
        "guide_status": (staged.get("guide") or {}).get("status"),
        "guide_hash": (staged.get("guide") or {}).get("content_hash"),
        "translation_status": (translation or {}).get("status"),
        "translation_hash": (translation or {}).get("content_hash"),
        "evidence": staged.get("evidence"),
    }
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--city", help="One city name, e.g. Tulum")
    target.add_argument("--all-cities", action="store_true",
                         help="Sync exactly the eight required guides from current grounded research")
    parser.add_argument("--summary", type=Path,
                        default=REPO_ROOT / "data" / "city_brochure_weekly_run.json",
                        help="Weekly run summary used by --all-cities")
    parser.add_argument("--research", type=Path,
                        help="Grounded city-research JSON; defaults to data/<city>_city_research.json")
    parser.add_argument("--collection-id", default=DEFAULT_CITY_GUIDES_COLLECTION_ID)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true",
                       help="Write and verify the existing Wix item")
    mode.add_argument("--dry-run", action="store_true",
                       help="Preview only (the default); do not write to Wix")
    parser.add_argument("--show-content", action="store_true",
                         help="Include generated HTML in preview output")
    parser.add_argument("--spanish", dest="spanish", action="store_true", default=None,
                         help="Also refresh the published Spanish city guide (default with --apply)")
    parser.add_argument("--no-spanish", dest="spanish", action="store_false",
                         help="Skip the Spanish city guide refresh")
    parser.add_argument("--publish-site", action="store_true",
                         help="Publish the Wix site after a successful apply so the new copy "
                              "reaches the live pages (also publishes unrelated pending edits)")
    parser.add_argument("--report", type=Path, help="Persist the complete validation report")
    parser.add_argument("--editorial", action="store_true",
                         help="Ask the editorial service to write the guides; the Wix adapter "
                              "only renders and delivers them. Not the default: the cutover "
                              "needs host configuration this lane does not have yet")
    parser.add_argument("--tenant", default="",
                         help="The tenant the editorial service is addressed for (with --editorial)")
    parser.add_argument("--project", default="",
                         help="The tenant's CrawlSEO project for the manifest (with --editorial; "
                              "defaults to CRAWLSEO_PROJECT_ID)")
    parser.add_argument("--provider-url",
                         default=os.getenv("EVIDENCE_PROVIDER_URL", DEFAULT_PROVIDER_URL),
                         help="The evidence provider (with --editorial)")
    parser.add_argument("--editorial-url",
                         default=os.getenv("EDITORIAL_URL", DEFAULT_EDITORIAL_URL),
                         help="The editorial service (with --editorial)")
    parser.add_argument("--poll-seconds", type=float, default=15.0,
                         help="Polling interval while an editorial generation runs")
    parser.add_argument("--editorial-timeout-seconds", type=float, default=0.0,
                         help="Per-generation deadline override; 0 uses the brief's own policy")
    parser.add_argument("--preview-post", default="", metavar="POST_ID",
                         help="Read a guide the service already stored instead of composing "
                              "and generating one; needs --editorial and --city, and costs "
                              "nothing. The renderer and Wix delivery still run")
    parser.add_argument("--preview-translation-post", default="", metavar="POST_ID",
                         help="The stored Spanish post to preview beside --preview-post")
    args = parser.parse_args(argv)
    if args.spanish is None:
        args.spanish = bool(args.apply)
    if args.preview_post or args.preview_translation_post:
        problem = ""
        if not args.editorial:
            problem = "--preview-post reads an editorial post; add --editorial"
        elif args.preview_translation_post and not args.preview_post:
            problem = "--preview-translation-post needs --preview-post"
        elif not args.city:
            problem = "--preview-post reads one city's stored guide; pass --city"
        if problem:
            print(json.dumps({"status": "failed", "error": problem}))
            return 2
    if not args.editorial and (args.tenant or args.project):
        # Mirror the weekly article lane: service-addressing parameters without
        # the flag would silently mean nothing.
        print(json.dumps({"status": "failed",
                          "error": "--tenant/--project address the editorial service; "
                                   "add --editorial"}))
        return 2

    if args.city:
        city_slug = re.sub(r"[^a-z0-9]+", "-", args.city.casefold()).strip("-")
        research_path = args.research or REPO_ROOT / "data" / f"{city_slug}_city_research.json"
        if args.editorial:
            # The editorial path reads its evidence from the manifest, so a
            # missing or stale packet is reportable context, not a failed city.
            research = None
            try:
                if research_path.is_file():
                    research = json.loads(research_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                research = None
            jobs = [{"city": args.city, "research": research,
                     "research_path": str(research_path) if research is not None else None}]
        else:
            try:
                if args.city == "Riviera Maya" and not args.research:
                    jobs = [j for j in _city_jobs(args.summary) if j["city"] == args.city]
                else:
                    research = json.loads(research_path.read_text(encoding="utf-8"))
                    _check_research(args.city, research)
                    jobs = [{"city": args.city, "research": research,
                             "research_path": str(research_path)}]
            except (OSError, ValueError, RuntimeError) as exc:
                print(json.dumps({"status": "failed",
                                  "error": f"research file unavailable: {type(exc).__name__}"}))
                return 2
    else:
        try:
            jobs = _city_jobs(args.summary, require_research=not args.editorial)
        except Exception as exc:
            print(json.dumps({"status": "failed", "error": f"{type(exc).__name__}: {exc}"}))
            return 2

    results = []
    failed = False
    for job in jobs:
        if job.get("status"):
            results.append(job)
            failed = failed or job["status"] == "failed"
            continue
        try:
            if args.editorial:
                result = _editorial_result(args, job)
            else:
                result = sync_existing_city_guide(
                    job["city"], job["research"],
                    dry_run=not args.apply,
                    collection_id=args.collection_id,
                    spanish=args.spanish,
                )
            result["research_path"] = job.get("research_path")
            result["brief_status"] = job.get("brief_status")
        except LaneError as exc:
            # The code is the report: the monitor and an operator branch on it,
            # and there is no fallback to the in-repo writer.
            result = {"city": job["city"], "status": "failed", "code": exc.code,
                      "error": f"{exc.code}: {exc.message}"}
        except Exception as exc:
            result = {"city": job["city"], "status": "failed",
                      "error": f"{type(exc).__name__}: {exc}"}
        if not args.show_content:
            result.pop("preview_html", None)
        failed = failed or result.get("status") not in {"updated", "unchanged", "planned_update"}
        spanish = result.get("spanish") or {}
        if spanish.get("status") == "failed":
            # The English guide is fine; surface the Spanish gap in the run
            # report and the exit code rather than hiding it.
            failed = True
        results.append(result)

    report = {
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "completion_status": "failed" if failed else "success",
        "required_cities": list(REQUIRED_CITIES) if args.all_cities else [args.city],
        "mode": "apply" if args.apply else "dry_run",
        "collection_id": args.collection_id,
        "spanish_enabled": bool(args.spanish),
        "editorial": bool(args.editorial),
        "city_count": len(results),
        "updated": sum(1 for row in results if row.get("status") == "updated"),
        "unchanged": sum(1 for row in results if row.get("status") == "unchanged"),
        "skipped": sum(1 for row in results if str(row.get("status", "")).startswith("skipped")),
        "held": sum(1 for row in results if row.get("status") == "held"),
        "failed": sum(1 for row in results if row.get("status") in {"failed", "ambiguous"}),
        "spanish_updated": sum(1 for row in results
                               if (row.get("spanish") or {}).get("status") == "updated"),
        "spanish_unchanged": sum(1 for row in results
                                 if (row.get("spanish") or {}).get("status") == "unchanged"),
        "spanish_failed": sum(1 for row in results
                              if (row.get("spanish") or {}).get("status") == "failed"),
        "results": results,
    }
    if args.publish_site and args.apply and any(
            row.get("status") in {"updated", "unchanged", "planned_update"} for row in results):
        # One failed city must not leave the whole site's weekly refresh
        # unpublished; the failure is already reported in the run summary.
        try:
            report["site_publish"] = publish_site()
        except Exception as exc:  # noqa: BLE001 - reported, not swallowed
            report["site_publish"] = {"status": "failed",
                                      "error": f"{type(exc).__name__}: {exc}"}
            report["completion_status"] = "failed"
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    if args.report:
        _write_report_atomically(args.report, report)
    return 2 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
