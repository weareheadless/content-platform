# -*- coding: utf-8 -*-
"""The census reads one snapshot and states its populations explicitly."""
from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import config, db

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "pipeline_census.py"
_SPEC = importlib.util.spec_from_file_location("pipeline_census", _SCRIPT)
pipeline_census = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(pipeline_census)


def _insert_publication(slug: str, payload: dict, created_at: str) -> None:
    conn = db.get_conn()
    conn.execute(
        """INSERT INTO publication_drafts
           (dev_slug, target, revision, generated_payload_json, overrides_json,
            effective_payload_json, validation_json, content_hash, status,
            created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (slug, "mcp", 1, "{}", "{}", json.dumps(payload), "{}", "hash", "approved",
         created_at, created_at),
    )
    draft_id = conn.execute("SELECT MAX(id) FROM publication_drafts").fetchone()[0]
    conn.execute(
        """INSERT INTO publication_revisions
           (dev_slug, target, draft_id, draft_revision, content_hash, payload_json,
            status, created_at)
           VALUES (?,?,?,?,?,?,?,?)""",
        (slug, "mcp", draft_id, 1, "hash", json.dumps(payload), "succeeded", created_at),
    )
    conn.commit()


class CensusTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "t.db"
        patch = mock.patch.object(config, "CATALOG_DB", self.path)
        patch.start()
        self.addCleanup(patch.stop)
        db._local.conn = None
        self.addCleanup(setattr, db._local, "conn", None)
        db.init_db()
        now = "2026-12-08T00:00:00+00:00"
        for slug, name, state in (("a", "A", "current"), ("b", "B", "current"),
                                  ("c", "C", "stale")):
            db.insert_development(
                {"slug": slug, "name": name, "location": "Tulum",
                 "zone": "Region 15", "property_type": "Condo",
                 "data_state": state},
                lifecycle_state="active", canonical_source="test",
            )
        conn = db.get_conn()
        conn.execute(
            """INSERT INTO development_drive_mappings
               (dev_slug, folder_id, folder_url, mapping_state, folder_kind,
                source, revision, is_current, created_at, updated_at)
               VALUES ('a','f1','u','verified','development_root','test',1,1,?,?)""",
            (now, now),
        )
        conn.execute(
            """INSERT INTO documents (dev_slug, drive_file_id, doc_type, created_at)
               VALUES ('a','d1','brochure',?)""", (now,),
        )
        conn.execute(
            """INSERT INTO extracted (dev_slug, drive_file_id, doc_type, data, created_at)
               VALUES ('a','d1','brochure','{}',?)""", (now,),
        )
        conn.execute(
            """INSERT INTO price_sqm (dev_slug, drive_file_id, currency, price_2_bed,
                                      size_m2_min, size_m2_max, created_at, updated_at)
               VALUES ('a','d1','MXN',4000000,80,120,?,?)""", (now, now),
        )
        conn.execute(
            """INSERT INTO wix_links (dev_slug, site_id, collection_id, item_id,
                                      link_state, created_at, updated_at)
               VALUES ('b','s','c','i','linked',?,?)""", (now, now),
        )
        conn.execute(
            """INSERT INTO catalog_review_cases
               (case_type, severity, dev_slug, status, summary, dedupe_key,
                created_at, updated_at)
               VALUES ('location_conflict','warning','a','open','x','k1',?,?)""",
            (now, now),
        )
        conn.commit()
        payload = {
            "development": {"location": "Tulum", "zone": "Region 15",
                            "property_type": "Condo"},
            "structured": {
                "price_range": "3,000,000 MXN", "currency": "MXN",
                "bedrooms_min": 2, "bedrooms_max": 3,
                "description": "x" * 130, "amenities": ["pool"],
            },
        }
        _insert_publication("a", payload, now)

    def test_population_and_consumer_counts(self):
        census = pipeline_census.build_census(self.path)
        self.assertEqual(census["population"]["developments"], 3)
        self.assertEqual(census["population"]["active"], 3)
        self.assertEqual(census["population"]["with_documents"], 1)
        self.assertEqual(census["publication"]["developments_with_approved_mcp_revision"], 1)
        # b is linked but has no approved revision; a is approved but not linked.
        self.assertEqual(census["consumers"]["susi_linked"], 1)
        self.assertEqual(census["consumers"]["susi_linked_without_mcp_revision"], 1)
        self.assertEqual(census["review"]["open_cases"], 1)

    def test_payload_coverage_uses_the_parsed_price_and_canonical_geography(self):
        census = pipeline_census.build_census(self.path)
        coverage = census["payload_coverage"]
        self.assertEqual(coverage["published"], 1)
        self.assertEqual(coverage["fields"]["price_parsed"], 1)
        self.assertEqual(coverage["geography"]["resolved"], 1)
        self.assertEqual(coverage["geography"]["neighbourhood:resolved"], 1)
        self.assertEqual(coverage["property_type"], {"condo": 1})

    def test_report_states_its_population_definitions(self):
        census = pipeline_census.build_census(self.path)
        self.assertIn("susi_updatable", census["population_definitions"])
        markdown = pipeline_census.render_markdown(census)
        self.assertIn("Pipeline census", markdown)
        self.assertIn("susi_linked_without_mcp_revision", markdown)


if __name__ == "__main__":
    unittest.main()
