"""Tests for scheduled City brochure freshness and delivery alerts."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from reaiupdate.scripts import monitor_city_brochures_weekly as monitor


class CityBrochureMonitorTest(unittest.TestCase):
    def _guide_report(self, cities=None, *, completed_at="2026-10-15T09:00:00Z",
                      mode="apply", completion_status="success"):
        from reaiupdate.webflow.wix_city_guides import REQUIRED_CITIES
        return {
            "mode": mode,
            "completed_at": completed_at,
            "completion_status": completion_status,
            "spanish_enabled": True,
            "required_cities": list(REQUIRED_CITIES),
            "results": [
                {"city": city, "status": "updated", "verified": True,
                 "spanish": {"status": "updated", "locale": "es"}}
                for city in (cities or REQUIRED_CITIES)
            ],
        }

    def _write_guides(self, root: Path, report: dict) -> None:
        (root / "wix_city_guides_weekly_run.json").write_text(
            json.dumps(report), encoding="utf-8",
        )

    def _lock(self, root: Path, *, started: str) -> Path:
        """Create the wrapper's lock file with a controlled start mtime."""
        lock_path = root / "city_brochures_weekly.lock"
        lock_path.write_text("", encoding="utf-8")
        epoch = datetime.fromisoformat(started.replace("Z", "+00:00")).timestamp()
        os.utime(lock_path, (epoch, epoch))
        return lock_path

    def test_independent_regional_failure_or_missing_city_is_not_hidden_by_brief_success(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summary_path = self._summary(root)
            guides = self._guide_report()
            self._write_guides(root, guides)
            now = datetime(2026, 10, 15, 10, tzinfo=timezone.utc)
            self.assertEqual(monitor.inspect_health(summary_path, lock_path=root / "lock", now=now)["status"], "healthy")
            guides["results"][6].update(status="failed", verified=False)
            self._write_guides(root, guides)
            report = monitor.inspect_health(summary_path, lock_path=root / "lock", now=now)
            self.assertTrue(any("Riviera Maya" in issue for issue in report["issues"]))
            guides["results"].pop(6)
            self._write_guides(root, guides)
            report = monitor.inspect_health(summary_path, lock_path=root / "lock", now=now)
            self.assertTrue(any("exact required cities" in issue for issue in report["issues"]))

    def _summary(self, root: Path, *, completed_at="2026-10-12T08:00:00Z",
                 completion_status="success", completed=True, package_age_seconds=0,
                 guides=True):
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
        # The guide report is part of the weekly contract; a healthy summary is
        # paired with a healthy guide report unless a test says otherwise.
        if guides:
            self._write_guides(root, self._guide_report())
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

    def test_obsolete_blog_article_report_is_not_required_or_checked(self):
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
            (root / "weekly_market_article_report.json").unlink()
            without_report = monitor.inspect_health(
                summary_path,
                lock_path=root / "lock",
                now=datetime(2026, 10, 15, 10, tzinfo=timezone.utc),
            )
        self.assertEqual(report["status"], "healthy")
        self.assertEqual(report["issues"], [])
        self.assertNotIn("wix_blog_article", report)
        self.assertEqual(without_report["status"], "healthy")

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
            lock_path = self._lock(root, started="2026-10-15T08:00:00Z")
            with patch.object(monitor, "_weekly_lock_held", return_value=True):
                in_progress = monitor.inspect_health(
                    summary_path, lock_path=lock_path, now=now,
                )
                stuck = monitor.inspect_health(
                    summary_path, lock_path=lock_path,
                    now=now.replace(hour=15),  # 7h, past the 6h default
                )
        self.assertEqual(in_progress["status"], "in_progress")
        self.assertEqual(stuck["status"], "alert")
        self.assertTrue(any("held its lock" in issue for issue in stuck["issues"]))

    def test_default_run_hours_allows_one_bounded_regeneration(self):
        # The city-guide lane allows two attempts per city; the measured worst
        # attempt on 2026-12-07 was 816s, so two attempts across nine cities can
        # exceed 4h. The default must stay clear of that measured bound.
        self.assertEqual(monitor.DEFAULT_MAX_RUN_HOURS, 6)

    def test_active_wrapper_after_research_completion_is_not_alarming(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            # The research summary is already complete, but the wrapper still
            # holds the lock while the guides run, so the guide report is
            # legitimately absent. That is progress, not a failure.
            summary_path = self._summary(root, guides=False)
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
            summary["started_at"] = "2026-10-15T08:00:00Z"
            summary["completed_at"] = "2026-10-15T08:30:00Z"
            summary_path.write_text(json.dumps(summary), encoding="utf-8")
            now = datetime(2026, 10, 15, 10, tzinfo=timezone.utc)
            lock_path = self._lock(root, started="2026-10-15T08:00:00Z")
            with patch.object(monitor, "_weekly_lock_held", return_value=True):
                active = monitor.inspect_health(
                    summary_path, lock_path=lock_path, now=now,
                )
                stuck = monitor.inspect_health(
                    summary_path, lock_path=lock_path,
                    now=now.replace(hour=15),  # 7h, past the 6h default
                )
        self.assertEqual(active["status"], "in_progress")
        self.assertEqual(active["issues"], [])
        self.assertEqual(stuck["status"], "alert")
        self.assertTrue(any("held its lock" in issue for issue in stuck["issues"]))

    def test_fresh_lock_overrides_previous_week_summary_start(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            # Only the previous week's summary is on disk; this week's wrapper
            # holds the lock and is still waiting for the market-data lock, so
            # the stale summary start must not be read as a stuck run.
            summary_path = self._summary(root, guides=False)
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
            summary["started_at"] = "2026-10-08T07:30:00Z"
            summary["completed_at"] = "2026-10-08T08:00:00Z"
            summary_path.write_text(json.dumps(summary), encoding="utf-8")
            now = datetime(2026, 10, 15, 10, tzinfo=timezone.utc)
            lock_path = self._lock(root, started="2026-10-15T09:00:00Z")
            with patch.object(monitor, "_weekly_lock_held", return_value=True):
                report = monitor.inspect_health(summary_path, lock_path=lock_path, now=now)
        self.assertEqual(report["status"], "in_progress")
        self.assertAlmostEqual(report["run_age_hours"], 1.0, places=1)

    def test_lock_without_usable_mtime_falls_back_to_summary_age(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summary_path = self._summary(root, guides=False)
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
            summary["started_at"] = "2026-10-15T08:00:00Z"
            summary["completed_at"] = "2026-10-15T08:30:00Z"
            summary_path.write_text(json.dumps(summary), encoding="utf-8")
            now = datetime(2026, 10, 15, 10, tzinfo=timezone.utc)
            with patch.object(monitor, "_weekly_lock_held", return_value=True):
                report = monitor.inspect_health(
                    summary_path, lock_path=root / "absent.lock", now=now,
                )
        self.assertEqual(report["status"], "in_progress")
        self.assertAlmostEqual(report["run_age_hours"], 2.0, places=1)

    def test_future_timestamps_do_not_stay_in_progress(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summary_path = self._summary(root, guides=False)
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
            summary["started_at"] = "2026-10-15T18:00:00Z"  # future
            summary["completed_at"] = "2026-10-15T18:30:00Z"
            summary_path.write_text(json.dumps(summary), encoding="utf-8")
            now = datetime(2026, 10, 15, 10, tzinfo=timezone.utc)
            lock_path = root / "city_brochures_weekly.lock"
            lock_path.write_text("", encoding="utf-8")
            os.utime(lock_path, ((now.timestamp() + 5 * 3600,) * 2))  # future mtime
            with patch.object(monitor, "_weekly_lock_held", return_value=True):
                report = monitor.inspect_health(summary_path, lock_path=lock_path, now=now)
        self.assertEqual(report["status"], "alert")
        self.assertIn("weekly run holds its lock but has no usable start time",
                      report["issues"])

    def test_missing_guide_report_alerts_with_reason(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summary_path = self._summary(root, guides=False)
            report = monitor.inspect_health(
                summary_path, lock_path=root / "lock",
                now=datetime(2026, 10, 15, 10, tzinfo=timezone.utc),
            )
        self.assertEqual(report["status"], "alert")
        self.assertIn("Wix City Guides: weekly report is missing", report["issues"])

    def test_malformed_guide_report_alerts_with_reason(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summary_path = self._summary(root, guides=False)
            (root / "wix_city_guides_weekly_run.json").write_text("{not json", encoding="utf-8")
            report = monitor.inspect_health(
                summary_path, lock_path=root / "lock",
                now=datetime(2026, 10, 15, 10, tzinfo=timezone.utc),
            )
        self.assertEqual(report["status"], "alert")
        self.assertTrue(any("weekly report is unreadable" in issue for issue in report["issues"]))

    def test_stale_guide_report_alerts_with_reason(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summary_path = self._summary(root, guides=False)
            self._write_guides(root, self._guide_report(completed_at="2026-10-01T09:00:00Z"))
            report = monitor.inspect_health(
                summary_path, lock_path=root / "lock",
                now=datetime(2026, 10, 15, 10, tzinfo=timezone.utc),
            )
        self.assertEqual(report["status"], "alert")
        self.assertTrue(any("no current completed apply report" in issue
                            for issue in report["issues"]))

    def test_failed_guide_report_alerts_with_per_city_reason(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summary_path = self._summary(root)
            guides = self._guide_report(completion_status="failed")
            guides["results"][3].update(status="failed", verified=False,
                                        error="Wix update did not verify")
            guides["results"][3]["spanish"] = {"status": "failed", "locale": "es",
                                               "error": "translation timed out"}
            self._write_guides(root, guides)
            report = monitor.inspect_health(
                summary_path, lock_path=root / "lock",
                now=datetime(2026, 10, 15, 10, tzinfo=timezone.utc),
            )
        self.assertEqual(report["status"], "alert")
        self.assertTrue(any("weekly report status is failed" in issue
                            for issue in report["issues"]))
        self.assertTrue(any("Puerto Aventuras: Wix City Guide failed" in issue
                            and "did not verify" in issue for issue in report["issues"]))
        self.assertTrue(any("Puerto Aventuras: Wix City Guide Spanish failed" in issue
                            and "translation timed out" in issue for issue in report["issues"]))

    def test_unverified_guide_city_alerts_with_reason(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summary_path = self._summary(root)
            guides = self._guide_report()
            guides["results"][2].update(verified=False)  # Cozumel
            self._write_guides(root, guides)
            report = monitor.inspect_health(
                summary_path, lock_path=root / "lock",
                now=datetime(2026, 10, 15, 10, tzinfo=timezone.utc),
            )
        self.assertEqual(report["status"], "alert")
        self.assertIn("Cozumel: Wix City Guide was written but not verified", report["issues"])

    def test_missing_spanish_guide_alerts_with_reason(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summary_path = self._summary(root)
            guides = self._guide_report()
            guides["results"][0].pop("spanish")  # Akumal
            self._write_guides(root, guides)
            report = monitor.inspect_health(
                summary_path, lock_path=root / "lock",
                now=datetime(2026, 10, 15, 10, tzinfo=timezone.utc),
            )
        self.assertEqual(report["status"], "alert")
        self.assertIn("Akumal: Wix City Guide Spanish missing", report["issues"])

    def test_prior_week_age_fresh_guide_report_still_alerts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summary_path = self._summary(root, guides=False)
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
            # This week's wrapper started (and finished research) on Monday.
            summary["started_at"] = "2026-10-15T07:30:00Z"
            summary["completed_at"] = "2026-10-15T08:00:00Z"
            summary_path.write_text(json.dumps(summary), encoding="utf-8")
            # Last week's guide report is only 170h old at the check, under the
            # 180h age limit, so age alone would call it current.
            self._write_guides(root, self._guide_report(completed_at="2026-10-08T08:00:00Z"))
            report = monitor.inspect_health(
                summary_path, lock_path=root / "lock",
                now=datetime(2026, 10, 15, 10, tzinfo=timezone.utc),
            )
        self.assertEqual(report["status"], "alert")
        self.assertTrue(any("predates the current run" in issue for issue in report["issues"]))
        self.assertFalse(any("no current completed apply report" in issue
                             for issue in report["issues"]))

    def test_malformed_results_shape_alerts_without_crashing(self):
        for results in (5, {"city": "Akumal"}, "not-a-list", None):
            with self.subTest(results=results):
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    summary_path = self._summary(root, guides=False)
                    guides = self._guide_report()
                    guides["results"] = results
                    self._write_guides(root, guides)
                    report = monitor.inspect_health(
                        summary_path, lock_path=root / "lock",
                        now=datetime(2026, 10, 15, 10, tzinfo=timezone.utc),
                    )
                self.assertEqual(report["status"], "alert")
                self.assertTrue(any("results" in issue for issue in report["issues"]))

    def test_wrong_root_guide_report_alerts_without_crashing(self):
        for document in ("[1, 2, 3]", "\"a string\"", "42"):
            with self.subTest(document=document):
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    summary_path = self._summary(root, guides=False)
                    (root / "wix_city_guides_weekly_run.json").write_text(
                        document, encoding="utf-8",
                    )
                    report = monitor.inspect_health(
                        summary_path, lock_path=root / "lock",
                        now=datetime(2026, 10, 15, 10, tzinfo=timezone.utc),
                    )
                self.assertEqual(report["status"], "alert")
                self.assertTrue(any("unreadable" in issue for issue in report["issues"]))

    def test_malformed_spanish_shape_alerts_without_crashing(self):
        for spanish in (7, ["es"], "updated"):
            with self.subTest(spanish=spanish):
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    summary_path = self._summary(root)
                    guides = self._guide_report()
                    guides["results"][0]["spanish"] = spanish  # Akumal
                    self._write_guides(root, guides)
                    report = monitor.inspect_health(
                        summary_path, lock_path=root / "lock",
                        now=datetime(2026, 10, 15, 10, tzinfo=timezone.utc),
                    )
                self.assertEqual(report["status"], "alert")
                self.assertIn("Akumal: Wix City Guide Spanish malformed", report["issues"])

    def test_non_string_status_alerts_without_crashing(self):
        for status in ({"updated": True}, ["updated"], 7):
            with self.subTest(status=status):
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    summary_path = self._summary(root)
                    guides = self._guide_report()
                    guides["results"][0]["status"] = status  # Akumal
                    self._write_guides(root, guides)
                    report = monitor.inspect_health(
                        summary_path, lock_path=root / "lock",
                        now=datetime(2026, 10, 15, 10, tzinfo=timezone.utc),
                    )
                self.assertEqual(report["status"], "alert")
                self.assertTrue(any("Akumal: Wix City Guide" in issue
                                    for issue in report["issues"]))

    def test_non_string_spanish_status_alerts_without_crashing(self):
        for spanish in ({"status": ["updated"]}, {"status": {"a": 1}}, {"status": 7}):
            with self.subTest(spanish=spanish):
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    summary_path = self._summary(root)
                    guides = self._guide_report()
                    guides["results"][0]["spanish"] = spanish  # Akumal
                    self._write_guides(root, guides)
                    report = monitor.inspect_health(
                        summary_path, lock_path=root / "lock",
                        now=datetime(2026, 10, 15, 10, tzinfo=timezone.utc),
                    )
                self.assertEqual(report["status"], "alert")
                self.assertTrue(any("Akumal: Wix City Guide Spanish" in issue
                                    for issue in report["issues"]))

    def _per_city_recovery(self, root: Path, *, slug="cancun", city="Cancun",
                           filename="cancun_recovery_20261215.json",
                           completed_at="2026-12-15T20:14:22Z",
                           research_status="grounded",
                           grounding_count=72, status="succeeded",
                           report_overrides=None):
        package = root / f"{slug}_city_brochure_package.json"
        package.write_text(json.dumps({"as_of": "2026-12-15T20:13:42Z"}), encoding="utf-8")
        result = {
            "city": city,
            "slug": slug,
            "status": status,
            "started_at": "2026-12-15T20:13:42Z",
            "completed_at": completed_at,
            "package_path": str(package),
            "research_status": research_status,
            "research_grounding_source_count": grounding_count,
            "research_source_count": grounding_count,
            "publication_ready": True,
            "refresh_exit_code": 0,
            "freshness": {"listing_gate_passed": True},
        }
        report = {
            "blocked": [],
            "failed": [],
            "not_started": [],
            "completed": True,
            "completed_at": completed_at,
            "started_at": "2026-12-15T20:13:42Z",
            "completion_status": "success",
            "results": [result],
        }
        report.update(report_overrides or {})
        (root / filename).write_text(json.dumps(report), encoding="utf-8")

    def _recovery_week_summary(self, root: Path, *, only_cancun=False):
        summary_path = self._summary(
            root, completed_at="2026-12-14T12:34:39Z", completion_status="partial",
        )
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        summary["started_at"] = "2026-12-14T12:30:02Z"
        summary["publication_mode"] = "research_packages"
        for row in summary["results"]:
            package = root / f"{row['slug']}_city_brochure_package.json"
            package.write_text(json.dumps({"as_of": "2026-12-14T12:30:00Z"}), encoding="utf-8")
            row.update({"status": "succeeded", "error": None})
        if only_cancun:
            summary["results"] = [row for row in summary["results"] if row["slug"] == "cancun"]
        for row in summary["results"]:
            if row["slug"] == "cancun":
                row.update({
                    "city": "Cancun",
                    "status": "failed",
                    "completed_at": "2026-12-14T12:34:39Z",
                    "error": "provider balance",
                })
                row.pop("package_path", None)
                row.pop("city_page_staging", None)
        summary_path.write_text(json.dumps(summary), encoding="utf-8")
        self._write_guides(root, self._guide_report(completed_at="2026-12-14T13:00:00Z"))
        return summary_path

    def test_newer_grounded_same_week_city_recovery_clears_only_that_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summary_path = self._recovery_week_summary(root)
            self._per_city_recovery(root)
            now = datetime(2026, 12, 15, 21, tzinfo=timezone.utc)
            report = monitor.inspect_health(summary_path, lock_path=root / "lock", now=now)
            self.assertEqual(report["status"], "healthy", report["issues"])
            self.assertEqual(report["summary"]["completion_status"], "success")
            self.assertFalse(any("Cancun: failed" in issue for issue in report["issues"]))

            # An unrelated failure must still alert even with Cancun recovered.
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
            for row in summary["results"]:
                if row["slug"] == "tulum":
                    row.update({
                        "status": "failed",
                        "error": "still failed",
                    })
            summary_path.write_text(json.dumps(summary), encoding="utf-8")
            report = monitor.inspect_health(summary_path, lock_path=root / "lock", now=now)
            self.assertEqual(report["status"], "alert")
            self.assertTrue(any("Tulum: failed" in issue for issue in report["issues"]))

    def test_invalid_per_city_recovery_is_ignored(self):
        cases = [
            {"filename": "tulum_recovery_20261215.json"},
            {"report_overrides": {"completed": False}},
            {"research_status": "ungrounded"},
            {"grounding_count": 0},
            {"status": "failed"},
            {"filename": "cancun_recovery_20261221.json",
             "completed_at": "2026-12-21T09:00:00Z"},
        ]
        for case in cases:
            with self.subTest(case=case):
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    summary_path = self._recovery_week_summary(root, only_cancun=True)
                    self._per_city_recovery(root, **case)
                    is_next_week = case.get("filename") == "cancun_recovery_20261221.json"
                    now = (datetime(2026, 12, 21, 10, tzinfo=timezone.utc)
                           if is_next_week
                           else datetime(2026, 12, 15, 21, tzinfo=timezone.utc))
                    report = monitor.inspect_health(
                        summary_path, lock_path=root / "lock", now=now,
                    )
                    self.assertEqual(report["status"], "alert")
                    self.assertTrue(any("Cancun: failed" in issue for issue in report["issues"]))

    def _summary_without_start(self, root: Path):
        summary_path = self._summary(root, guides=False)
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        summary["started_at"] = None
        summary["completed_at"] = None
        summary_path.write_text(json.dumps(summary), encoding="utf-8")
        return summary_path

    def test_held_lock_without_usable_start_falls_back_to_lock_mtime(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summary_path = self._summary_without_start(root)
            lock_path = root / "city_brochures_weekly.lock"
            lock_path.write_text("", encoding="utf-8")
            now = datetime(2026, 10, 15, 10, tzinfo=timezone.utc)
            os.utime(lock_path, (now.timestamp() - 3600, now.timestamp() - 3600))
            with patch.object(monitor, "_weekly_lock_held", return_value=True):
                report = monitor.inspect_health(summary_path, lock_path=lock_path, now=now)
        self.assertEqual(report["status"], "in_progress")
        self.assertAlmostEqual(report["run_age_hours"], 1.0, places=1)

    def test_held_lock_without_usable_start_and_old_mtime_alerts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summary_path = self._summary_without_start(root)
            lock_path = root / "city_brochures_weekly.lock"
            lock_path.write_text("", encoding="utf-8")
            now = datetime(2026, 10, 15, 10, tzinfo=timezone.utc)
            os.utime(lock_path, (now.timestamp() - 7 * 3600, now.timestamp() - 7 * 3600))
            with patch.object(monitor, "_weekly_lock_held", return_value=True):
                report = monitor.inspect_health(
                    summary_path, lock_path=lock_path, now=now,
                )
        self.assertEqual(report["status"], "alert")
        self.assertTrue(any("held its lock" in issue for issue in report["issues"]))

    def test_held_lock_without_usable_start_or_mtime_alerts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summary_path = self._summary_without_start(root)
            with patch.object(monitor, "_weekly_lock_held", return_value=True):
                report = monitor.inspect_health(
                    summary_path, lock_path=root / "absent.lock",
                    now=datetime(2026, 10, 15, 10, tzinfo=timezone.utc),
                )
        self.assertEqual(report["status"], "alert")
        self.assertIn("weekly run holds its lock but has no usable start time",
                      report["issues"])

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
