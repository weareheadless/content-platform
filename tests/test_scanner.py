# -*- coding: utf-8 -*-
"""Tests for the Phase 2 incremental scanner logic (scripts.scan_mcp_updates).

Covers the pure, Drive-independent pieces:
  - should_process: md5-based skip/process decision
  - detect_fresh_tag: construction/showroom image tagging
  - recompute_delivery_statuses: derives delivery_date/status from raw value
"""
import importlib.util
import unittest
from pathlib import Path
from unittest import mock

# /MCP/scripts is not a package (no __init__.py) and `scripts` on sys.path
# resolves to /REAIupdate/scripts, so load the scanner module by file path.
_SCANNER_PATH = Path(__file__).resolve().parent.parent / "scripts" / "scan_mcp_updates.py"
_spec = importlib.util.spec_from_file_location("scan_mcp_updates", _SCANNER_PATH)
scanner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(scanner)


class ShouldProcessTest(unittest.TestCase):
    def test_new_file_processes(self):
        self.assertTrue(scanner.should_process(None, "abc123"))

    def test_unchanged_skips(self):
        self.assertFalse(scanner.should_process("abc123", "abc123"))

    def test_changed_processes(self):
        self.assertTrue(scanner.should_process("abc123", "def456"))

    def test_existing_but_new_md5_none(self):
        # Existing row but no new md5 -> treat as changed (reprocess).
        self.assertTrue(scanner.should_process("abc123", None))


class DetectFreshTagTest(unittest.TestCase):
    def test_construction_keywords(self):
        cases = [
            "construction_progress_01.jpg",
            "avance_obra_02.jpg",
            "progress_phase_3.jpg",
            "estructura_edificio.jpg",
            "foundation_work.jpg",
            "cimentacion.jpg",
            "roofing_installed.jpg",
            "techado.jpg",
            "finishes_kitchen.jpg",
            "acabados_sala.jpg",
            "phase_2.jpg",
            "fase_1.jpg",
        ]
        for name in cases:
            self.assertEqual(scanner.detect_fresh_tag(name), "construction", name)

    def test_showroom_keywords(self):
        cases = [
            "showroom_interior.jpg",
            "model_home.jpg",
            "casa_muestra.jpg",
        ]
        for name in cases:
            self.assertEqual(scanner.detect_fresh_tag(name), "showroom", name)

    def test_showroom_wins_over_construction(self):
        # "showroom" is checked first; a name with both tags -> showroom.
        self.assertEqual(
            scanner.detect_fresh_tag("showroom_construction.jpg"), "showroom"
        )

    def test_normal_image_returns_none(self):
        cases = [
            "IMG_1234.jpg",
            "render_front.jpg",
            "pool_area.jpg",
            "master_plan.jpg",
            "photo_1.webp",
            "",
            None,
        ]
        for name in cases:
            self.assertIsNone(scanner.detect_fresh_tag(name), name)

    def test_case_insensitive(self):
        self.assertEqual(scanner.detect_fresh_tag("CONSTRUCTION_01.JPG"), "construction")
        self.assertEqual(scanner.detect_fresh_tag("ShowRoom.jpg"), "showroom")


class RecomputeDeliveryStatusesTest(unittest.TestCase):
    def test_derives_status_and_date(self):
        devs = [
            {"slug": "a", "delivery": "jun-2027"},
            {"slug": "b", "delivery": "Inmediata"},
            {"slug": "c", "delivery": None},  # skipped
            {"slug": "d", "delivery": ""},    # skipped
        ]
        with mock.patch.object(scanner.db, "list_developments", return_value=devs) as m_list, \
             mock.patch.object(scanner.db, "update_development_delivery") as m_update:
            updated = scanner.recompute_delivery_statuses()

        m_list.assert_called_once()
        self.assertEqual(updated, 2)
        # a: jun-2027 -> future -> under_construction
        m_update.assert_any_call("a", "2027-06-01", "under_construction")
        # b: Inmediata -> ready, no date
        m_update.assert_any_call("b", None, "ready")
        # c and d must NOT be updated.
        for call in m_update.call_args_list:
            self.assertNotIn(call.args[0], ("c", "d"))

    def test_no_delivery_values_updates_nothing(self):
        devs = [{"slug": "a", "delivery": None}, {"slug": "b", "delivery": ""}]
        with mock.patch.object(scanner.db, "list_developments", return_value=devs), \
             mock.patch.object(scanner.db, "update_development_delivery") as m_update:
            updated = scanner.recompute_delivery_statuses()
        self.assertEqual(updated, 0)
        m_update.assert_not_called()


if __name__ == "__main__":
    unittest.main()
