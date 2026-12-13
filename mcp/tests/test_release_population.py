# -*- coding: utf-8 -*-
"""Frozen release population: identity, determinism and read-only verification.

The benchmark must be addressed by revision identity, not by rebuilding today's
candidates. These tests pin the contractions:

- ``--freeze`` keeps the latest succeeded MCP revision per slug and records the
  stored payload hash, review decision/omissions and delivery states;
- the frozen file is byte-identical on a rerun over unchanged storage;
- ``--verify`` reports ``same`` against unchanged storage, then ``moved`` for a
  changed payload and ``missing`` for a removed revision;
- verification writes nothing (the catalogue bytes and frozen file are intact);
- absent negative controls are reported as absent, never as a failed outcome.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import config, db

_SCRIPT = (
    Path(__file__).resolve().parent.parent
    / "scripts" / "freeze_release_population.py"
)
_spec = importlib.util.spec_from_file_location("freeze_release_population", _SCRIPT)
freeze = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(freeze)


def _sha(payload: dict) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True).encode("utf-8")
    ).hexdigest()


class ReleasePopulationTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.db_path = Path(self.dir.name) / "catalog.db"
        patch = mock.patch.object(config, "CATALOG_DB", self.db_path)
        patch.start()
        self.addCleanup(patch.stop)
        db._local.conn = None
        self.addCleanup(setattr, db._local, "conn", None)
        db.init_db()
        for slug in ("alpha", "beta"):
            db.insert_development(
                {"slug": slug, "name": slug.title(), "location": "Tulum",
                 "zone": "Region 15"},
                lifecycle_state="active", canonical_source="test",
            )
        self.out = Path(self.dir.name) / "frozen.json"

    def _publish(self, slug: str, payload: dict, *, state: str = "held") -> dict:
        return db.create_publication_with_deliveries(
            slug, "mcp", payload=payload,
            content_hash=f"hash-{slug}-{payload['n']}",
            delivery_targets=("wix",), delivery_states={"wix": state},
            review_decision="approve_with_omissions",
            review_omitted_fields=["bathrooms", "lot_area_m2_min"],
        )["revision"]

    def _freeze(self) -> dict:
        # The tool reads immutable=1, which ignores an uncheckpointed WAL. A
        # quiescent catalogue (the normal case) has nothing left in the WAL.
        db.wal_checkpoint("TRUNCATE")
        db.close_conn()
        code = freeze.main(["--freeze", str(self.out), "--db", str(self.db_path)])
        self.assertEqual(code, 0)
        return json.loads(self.out.read_text(encoding="utf-8"))

    def test_freeze_picks_latest_per_slug_and_is_deterministic(self):
        self._publish("alpha", {"n": 1, "body": "old"})
        latest = self._publish("alpha", {"n": 2, "body": "new"})
        beta = self._publish("beta", {"n": 1, "body": "beta"}, state="pending")

        document = self._freeze()

        self.assertEqual(document["schema"], "release-population/1")
        self.assertEqual([e["dev_slug"] for e in document["entries"]],
                         ["alpha", "beta"])
        alpha, beta_entry = document["entries"]
        self.assertEqual(alpha["revision_id"], latest["id"])
        self.assertEqual(alpha["payload_sha256"], _sha({"n": 2, "body": "new"}))
        self.assertEqual(alpha["review_decision"], "approve_with_omissions")
        self.assertEqual(alpha["review_omitted_fields"],
                         ["bathrooms", "lot_area_m2_min"])
        self.assertEqual(alpha["deliveries"], [{"target": "wix", "state": "held"}])
        self.assertEqual(beta_entry["revision_id"], beta["id"])
        self.assertEqual(beta_entry["deliveries"], [{"target": "wix", "state": "pending"}])

        summary = document["summary"]
        self.assertEqual(summary["entries"], 2)
        self.assertEqual(summary["wix_held"], 1)
        self.assertEqual(summary["negative_controls"],
                         {"found": 0, "absent": 5, "total": 5})
        self.assertTrue(all(c["outcome"] == "absent"
                            for c in document["negative_controls"]))
        self.assertTrue(all("no failed publication-path job" in c["blocking_reason"]
                            for c in document["negative_controls"]))

        first = self.out.read_bytes()
        self._freeze()
        self.assertEqual(self.out.read_bytes(), first,
                         "an unchanged rerun must be byte-identical")

    def test_verify_same_then_moved_and_missing_without_writing(self):
        latest = self._publish("alpha", {"n": 2})
        beta = self._publish("beta", {"n": 1})
        self._freeze()
        frozen_bytes = self.out.read_bytes()

        code = freeze.main(["--verify", str(self.out), "--db", str(self.db_path)])
        self.assertEqual(code, 0)

        conn = db.get_conn()

        # A newer revision for alpha and a removed beta revision.
        self._publish("alpha", {"n": 3})
        conn.execute("DELETE FROM publication_revisions WHERE id=?", (beta["id"],))
        conn.commit()
        db.wal_checkpoint("TRUNCATE")
        db.close_conn()
        before = (self.db_path.stat().st_size, self.db_path.stat().st_mtime_ns)

        with mock.patch("sys.stdout") as stdout:
            code = freeze.main(["--verify", str(self.out), "--db", str(self.db_path)])
        self.assertEqual(code, 1)
        printed = "".join(call.args[0] for call in stdout.write.call_args_list)
        self.assertIn("same=0 moved=1 missing=1", printed)
        self.assertIn("moved", printed)
        self.assertIn("missing", printed)
        self.assertIn("DRIFT detected", printed)

        # Verification is read-only: neither the catalogue nor the frozen file moved.
        after = (self.db_path.stat().st_size, self.db_path.stat().st_mtime_ns)
        self.assertEqual(before, after)
        self.assertEqual(self.out.read_bytes(), frozen_bytes)
        self.assertFalse(Path(str(self.db_path) + "-journal").exists())

        # The same comparison is available without the CLI side effects.
        conn = freeze.open_readonly(self.db_path)
        try:
            result = freeze.verify_population(
                conn, json.loads(frozen_bytes.decode("utf-8")))
        finally:
            conn.close()
        self.assertEqual((result["same"], result["moved"], result["missing"]),
                         (0, 1, 1))
        self.assertEqual({c["dev_slug"]: c["status"] for c in result["changes"]},
                         {"alpha": "moved", "beta": "missing"})
        self.assertFalse(result["ok"])

    def test_verify_reports_moved_when_only_the_payload_changes(self):
        revision = self._publish("alpha", {"n": 1})
        self._publish("beta", {"n": 1})
        self._freeze()

        conn = db.get_conn()
        conn.execute(
            "UPDATE publication_revisions SET payload_json=? WHERE id=?",
            (json.dumps({"n": 9}, sort_keys=True), revision["id"]),
        )
        conn.commit()
        db.wal_checkpoint("TRUNCATE")
        db.close_conn()

        conn = freeze.open_readonly(self.db_path)
        try:
            result = freeze.verify_population(
                conn, json.loads(self.out.read_text(encoding="utf-8")))
        finally:
            conn.close()
        self.assertEqual(result["moved"], 1)
        self.assertEqual(result["missing"], 0)
        change = result["changes"][0]
        self.assertEqual(change["dev_slug"], "alpha")
        self.assertEqual(change["frozen_revision_id"], change["current_revision_id"])
        self.assertTrue(change["payload_changed"])


if __name__ == "__main__":
    unittest.main()
