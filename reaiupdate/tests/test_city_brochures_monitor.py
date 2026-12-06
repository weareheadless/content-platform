"""Tests for scheduled City brochure freshness and delivery alerts."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from reaiupdate.scripts import monitor_city_brochures_weekly as monitor


class CityBrochureMonitorTest(unittest.TestCase):
    def test_independent_regional_failure_or_missing_city_is_not_hidden_by_brief_success(self):
        from reaiupdate.webflow.wix_city_guides import REQUIRED_CITIES
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summary_path = self._summary(root)
            guides = {"mode": "apply", "completed_at": "2026-10-15T09:00:00Z",
                      "results": [{"city": city, "status": "updated", "verified": True}
                                  for city in REQUIRED_CITIES]}
            path = root / "wix_city_guides_weekly_run.json"
            path.write_text(json.dumps(guides))
            now = datetime(2026, 10, 15, 10, tzinfo=timezone.utc)
            self.assertEqual(monitor.inspect_health(summary_path, lock_path=root / "lock", now=now)["status"], "healthy")
            guides["results"][6].update(status="failed", verified=False)
            path.write_text(json.dumps(guides))
            report = monitor.inspect_health(summary_path, lock_path=root / "lock", now=now)
            self.assertTrue(any("Riviera Maya" in issue for issue in report["issues"]))
            guides["results"].pop(6)
            path.write_text(json.dumps(guides))
            report = monitor.inspect_health(summary_path, lock_path=root / "lock", now=now)
            self.assertTrue(any("exact required cities" in issue for issue in report["issues"]))

    def _summary(self, root: Path, *, completed_at="2026-10-12T08:00:00Z",
                 completion_status="success", completed=True, package_age_seconds=0):
        import os
        from reaiupdate.webflow.home_market_desk import HOME_CITIES

        # The monitor checks the homepage contract too: every featured city must
        # be in the weekly selection and must have a package inside the desk's
        # freshness window. Bacalar stays first so status assertions keep their
        # original target.
        ordered = [("Bacalar", "bacalar")] + [
            (city, slug) for city, slug in HOME_CITIES if slug != "bacalar"
        ]
        timestamp = datetime(2026, 10, 15, 9, tzinfo=timezone.utc).timestamp() - package_age_seconds
        results = []
        for city, slug in ordered:
            package = root / f"{slug}_city_brochure_package.json"
            package.write_text(json.dumps({"as_of": "2026-10-12T07:30:00Z"}), encoding="utf-8")
            os.utime(package, (timestamp, timestamp))
            results.append({
                "city": city,
                "slug": slug,
                "status": "published" if completion_status == "success" else "blocked",
                "package_path": str(package),
                "city_page_staging": {"published_item": True},
                "error": None if completion_status == "success" else "freshness gate",
            })
        summary = {
            "generated_at": "2026-10-12T07:30:00Z",
            "started_at": "2026-10-12T07:30:00Z",
            "completed_at": completed_at,
            "completed": completed,
            "completion_status": completion_status,
            "publication_mode": "live_locales",
            "results": results,
        }
        summary_path = root / "weekly-summary.json"
        summary_path.write_text(json.dumps(summary), encoding="utf-8")
        return summary_path

    def test_recent_fully_published_run_is_healthy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summary_path = self._summary(root)
            report = monitor.inspect_health(
                summary_path,
                lock_path=root / "not-running.lock",
                now=datetime(2026, 10, 15, 10, tzinfo=timezone.utc),
            )
        self.assertEqual(report["status"], "healthy")
        self.assertEqual(report["issues"], [])

    def test_homepage_city_past_the_freshness_window_alerts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summary_path = self._summary(root)
            (root / "cancun_city_brochure_package.json").write_text(
                json.dumps({"as_of": "2026-09-30T07:30:00Z"}), encoding="utf-8",
            )
            report = monitor.inspect_health(
                summary_path,
                lock_path=root / "lock",
                now=datetime(2026, 10, 15, 10, tzinfo=timezone.utc),
            )
        self.assertEqual(report["status"], "alert")
        self.assertTrue(any("Cancún" in issue and "shortlist is hidden" in issue
                            for issue in report["issues"]))

    def test_blocked_wix_blog_article_alerts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summary_path = self._summary(root)
            (root / "weekly_market_article_report.json").write_text(json.dumps({
                "completed_at": "2026-10-15T09:30:00Z",
                "completion_status": "blocked",
                "error": "material factual issue remained",
            }), encoding="utf-8")
            report = monitor.inspect_health(
                summary_path,
                lock_path=root / "lock",
                now=datetime(2026, 10, 15, 10, tzinfo=timezone.utc),
            )
        self.assertEqual(report["status"], "alert")
        self.assertTrue(any("Wix Blog" in issue and "blocked" in issue
                            for issue in report["issues"]))

    def test_published_wix_blog_article_is_healthy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summary_path = self._summary(root)
            (root / "weekly_market_article_report.json").write_text(json.dumps({
                "completed_at": "2026-10-15T09:30:00Z",
                "completion_status": "success",
                "editorial_outcome": "published",
            }), encoding="utf-8")
            report = monitor.inspect_health(
                summary_path,
                lock_path=root / "lock",
                now=datetime(2026, 10, 15, 10, tzinfo=timezone.utc),
            )
        self.assertEqual(report["status"], "healthy")
        self.assertEqual(report["issues"], [])

    def test_homepage_city_missing_from_the_weekly_selection_alerts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summary_path = self._summary(root)
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
            summary["results"] = [row for row in summary["results"] if row["slug"] != "cancun"]
            summary_path.write_text(json.dumps(summary), encoding="utf-8")
            report = monitor.inspect_health(
                summary_path,
                lock_path=root / "lock",
                now=datetime(2026, 10, 15, 10, tzinfo=timezone.utc),
            )
        self.assertEqual(report["status"], "alert")
        self.assertTrue(any("Cancún" in issue and "missing from the weekly run selection" in issue
                            for issue in report["issues"]))

    def test_targeted_recovery_counts_as_coverage_of_a_homepage_city(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summary_path = self._summary(root)
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
            summary["results"] = [row for row in summary["results"] if row["slug"] != "cancun"]
            summary_path.write_text(json.dumps(summary), encoding="utf-8")
            (root / "city_brochure_recovery_2026-10-15.json").write_text(
                json.dumps({
                    "city_selection": "explicit",
                    "started_at": "2026-10-15T08:30:00Z",
                    "completed_at": "2026-10-15T09:30:00Z",
                    "completed": True,
                    "completion_status": "success",
                    "results": [{
                        "city": "Cancún",
                        "slug": "cancun",
                        "status": "published",
                        "completed_at": "2026-10-15T09:20:00Z",
                    }],
                }),
                encoding="utf-8",
            )
            report = monitor.inspect_health(
                summary_path,
                lock_path=root / "lock",
                now=datetime(2026, 10, 15, 10, tzinfo=timezone.utc),
            )
        self.assertFalse(any("missing from the weekly run selection" in issue
                             for issue in report["issues"]))
        self.assertEqual(report["status"], "healthy")

    def test_missing_and_stale_summaries_alert(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            missing = monitor.inspect_health(
                root / "missing.json", lock_path=root / "lock",
            )
            summary_path = self._summary(
                root, completed_at="2026-10-06T07:00:00Z",
            )
            stale = monitor.inspect_health(
                summary_path,
                lock_path=root / "lock",
                now=datetime(2026, 10, 15, 10, tzinfo=timezone.utc),
            )
        self.assertEqual(missing["status"], "alert")
        self.assertIn("summary is missing", missing["issues"][0])
        self.assertEqual(stale["status"], "alert")
        self.assertTrue(any("hours old" in issue for issue in stale["issues"]))

    def test_partial_city_run_alerts_and_identifies_blocked_city(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summary_path = self._summary(
                root, completion_status="partial",
            )
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
            summary["results"][0]["city"] = "Holbox"
            summary["results"][0]["error"] = "no eligible fresh listings"
            summary_path.write_text(json.dumps(summary), encoding="utf-8")
            report = monitor.inspect_health(
                summary_path,
                lock_path=root / "lock",
                now=datetime(2026, 10, 15, 10, tzinfo=timezone.utc),
            )
        self.assertEqual(report["status"], "alert")
        self.assertTrue(any("partial" in issue for issue in report["issues"]))
        self.assertTrue(any("Holbox" in issue and "fresh listings" in issue
                            for issue in report["issues"]))

    def test_active_run_is_not_reported_stale_until_it_exceeds_runtime_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summary_path = self._summary(
                root, completed_at=None, completed=False, completion_status="running",
            )
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
            summary["started_at"] = "2026-10-15T08:00:00Z"
            summary_path.write_text(json.dumps(summary), encoding="utf-8")
            now = datetime(2026, 10, 15, 10, tzinfo=timezone.utc)
            with patch.object(monitor, "_weekly_lock_held", return_value=True):
                in_progress = monitor.inspect_health(summary_path, now=now)
                stuck = monitor.inspect_health(
                    summary_path,
                    now=now.replace(hour=14),
                    max_run_hours=4,
                )
        self.assertEqual(in_progress["status"], "in_progress")
        self.assertEqual(stuck["status"], "alert")
        self.assertTrue(any("held its lock" in issue for issue in stuck["issues"]))

    def test_email_alert_is_deduplicated_until_failure_signature_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summary_path = self._summary(
                root, completion_status="partial",
            )
            report = monitor.inspect_health(
                summary_path,
                lock_path=root / "lock",
                now=datetime(2026, 10, 15, 10, tzinfo=timezone.utc),
            )
            state = root / "logs" / "alert-state.json"
            with patch.object(monitor, "_send_email", return_value=True) as send:
                self.assertTrue(monitor.deliver_alert(report, state))
                self.assertTrue(monitor.deliver_alert(report, state))
        self.assertEqual(send.call_count, 1)

    def test_stale_age_increase_does_not_realert_for_same_failed_run(self):
        base = {
            "summary": {"generated_at": "2026-10-06T07:00:00Z",
                        "completion_status": "success"},
        }
        first = {
            **base,
            "issues": ["latest completed weekly run is 190.0 hours old (limit 180)"],
        }
        later = {
            **base,
            "issues": ["latest completed weekly run is 214.0 hours old (limit 180)"],
        }
        self.assertEqual(monitor._alert_signature(first), monitor._alert_signature(later))

    def test_interrupted_all_city_summary_merges_later_completed_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summary_path = root / "city_brochure_weekly_run.json"
            base = {
                "city_selection": "all_defined_cities",
                "started_at": "2026-10-15T16:00:00Z",
                "completed": False,
                "completion_status": "running",
                "results": [
                    {"city": "Cozumel", "slug": "cozumel", "status": "published",
                     "started_at": "2026-10-15T16:01:00Z",
                     "completed_at": "2026-10-15T16:05:00Z"},
                    {"city": "Bacalar", "slug": "bacalar", "status": "not_started",
                     "started_at": None, "completed_at": None},
                ],
            }
            recovery = {
                "city_selection": "explicit",
                "started_at": "2026-10-15T16:10:00Z",
                "completed_at": "2026-10-15T16:20:00Z",
                "completed": True,
                "completion_status": "success",
                "results": [{
                    "city": "Bacalar", "slug": "bacalar", "status": "published",
                    "started_at": "2026-10-15T16:10:00Z",
                    "completed_at": "2026-10-15T16:20:00Z",
                }],
            }
            summary_path.write_text(json.dumps(base), encoding="utf-8")
            (root / "city_brochure_recovery_2026-10-15.json").write_text(
                json.dumps(recovery), encoding="utf-8",
            )
            merged = monitor._merge_completed_recoveries(
                summary_path, monitor._read_json(summary_path),
            )

        self.assertTrue(merged["completed"])
        self.assertEqual(merged["completion_status"], "success")
        self.assertEqual(merged["status_counts"]["published"], 2)
        self.assertEqual(len(merged["reconciled_recovery_summaries"]), 1)


if __name__ == "__main__":
    unittest.main()
