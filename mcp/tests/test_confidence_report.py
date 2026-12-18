# -*- coding: utf-8 -*-
"""Read-only confidence report and CLI (owner decision 2026-12-18)."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import config, db, operations_service


class ConfidenceReportTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        patch = mock.patch.object(config, "CATALOG_DB", Path(self.dir.name) / "t.db")
        patch.start()
        self.addCleanup(patch.stop)
        db._local.conn = None
        self.addCleanup(setattr, db._local, "conn", None)
        db.init_db()
        for slug in ("alpha", "beta", "legacy"):
            db.insert_development({
                "slug": slug, "name": slug.title(), "location": "Tulum",
                "zone": "Region 15", "status": "Presale",
            }, lifecycle_state="active", canonical_source="test")

    def _revision(self, slug, generated, *, hash_value):
        return db.create_publication_with_deliveries(
            slug, "mcp",
            payload={"development": {"name": slug.title(), "location": "Tulum"},
                     "structured": {"price_range": "100,000 USD", "currency": "USD"}},
            content_hash=hash_value, delivery_targets=[],
            generated_content=generated,
        )["revision"]

    def _seed(self):
        self._revision("alpha", {
            "seo_title": "Alpha", "description_html": "<p>Alpha</p>",
            "flow": "read_write_check", "flow_version": "1",
            "confidence": {
                "level": "low",
                "reasons": ["doubtful core fact: bathrooms",
                            "sentences removed from 2 blocks"],
                "sources_newest": "2024-01-01",
            },
            "fact_status": {"bathrooms": "doubtful", "size_m2": "verified"},
            "spec_rows": {
                "en": [{"label": "Area", "value": "68 m²"},
                       {"label": "Bathrooms", "value": "N/A"},
                       {"label": "Garage Spaces", "value": "N/A"}],
                "es": [{"label": "Área", "value": "68 m²"}],
            },
            "audit": [{"round": "check", "field": "bathrooms",
                       "problem": "the source is ambiguous",
                       "kind": "fact_suspicion"}],
        }, hash_value="alpha-hash")
        self._revision("beta", {
            "seo_title": "Beta", "description_html": "<p>Beta</p>",
            "flow": "read_write_check", "flow_version": "1",
            "confidence": {"level": "high", "reasons": [],
                           "sources_newest": "2026-06-01"},
            "fact_status": {"size_m2": "verified"},
            "spec_rows": {"en": [{"label": "Area", "value": "50 m²"}], "es": []},
            "audit": [],
        }, hash_value="beta-hash")
        # A legacy revision with no READ -> WRITE -> CHECK freeze is skipped.
        self._revision("legacy", {"description_html": "<p>Old</p>"},
                       hash_value="legacy-hash")

    def test_report_returns_latest_flow_revision_fields_and_filters_level(self):
        self._seed()
        rows = operations_service.listing_confidence_report()
        by_slug = {row["slug"]: row for row in rows}
        self.assertEqual(set(by_slug), {"alpha", "beta"})
        alpha = by_slug["alpha"]
        self.assertEqual(alpha["level"], "low")
        self.assertEqual(alpha["reasons"], [
            "doubtful core fact: bathrooms",
            "sentences removed from 2 blocks",
        ])
        self.assertEqual(alpha["sources_newest"], "2024-01-01")
        self.assertEqual(alpha["na_fields"], ["Bathrooms", "Garage Spaces"])
        self.assertEqual(alpha["audit"][0]["field"], "bathrooms")
        self.assertEqual(alpha["fact_status"]["bathrooms"], "doubtful")
        self.assertEqual(by_slug["beta"]["level"], "high")
        self.assertEqual(by_slug["beta"]["na_fields"], [])

        low = operations_service.listing_confidence_report(level="low")
        self.assertEqual([row["slug"] for row in low], ["alpha"])

    def test_report_is_read_only_and_model_free(self):
        self._seed()
        with mock.patch.object(
                operations_service.read_write_check, "run",
                side_effect=AssertionError("a model call must not run")):
            rows = operations_service.listing_confidence_report()
        self.assertEqual({row["slug"] for row in rows}, {"alpha", "beta"})

    def test_cli_table_and_low_filter(self):
        self._seed()
        script_path = (Path(__file__).resolve().parent.parent
                       / "scripts" / "confidence_report.py")
        spec = importlib.util.spec_from_file_location(
            "confidence_report_script_test", script_path)
        script = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(script)

        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            status = script.main(["--level", "low"])
        self.assertEqual(status, 0)
        text = output.getvalue()
        self.assertIn("Slug", text)
        self.assertIn("alpha", text)
        self.assertIn("low", text)
        self.assertIn("Bathrooms, Garage Spaces", text)
        self.assertNotIn("beta", text)

        all_output = io.StringIO()
        with contextlib.redirect_stdout(all_output):
            script.main([])
        self.assertIn("beta", all_output.getvalue())


if __name__ == "__main__":
    unittest.main()
