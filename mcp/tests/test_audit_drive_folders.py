# -*- coding: utf-8 -*-
"""Tests for read-only Drive folder structure/content signals."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import audit_drive_folders as audit  # noqa: E402


def _file(name, path):
    return {"name": name, "path": path}


class FolderContentAuditTest(unittest.TestCase):
    def test_detects_known_project_children_in_city_parent(self):
        dev = {"slug": "distrito-morelos", "name": "Distrito Morelos"}
        files = [
            _file("UBICACION PUERTO MORELOS.png", "UBICACION PUERTO MORELOS.png"),
            _file("DISTRITO PUERTO BROCHURE.pdf",
                  "DISTRITO PUERTO (ENTREGA INMEDIATA)/BROCHURE/DISTRITO PUERTO BROCHURE.pdf"),
            _file("MUSA DEL PUERTO PRECIOS.pdf",
                  "MUSA DEL PUERTO (AGO 2027)/PRICE LIST/MUSA DEL PUERTO PRECIOS.pdf"),
            _file("THEA PRICES.pdf", "THEA CONDOS (DIC 27)/THEA PRICES.pdf"),
        ]
        subfolders = [
            {"id": "thea-folder", "name": "THEA CONDOS (DIC 27)"},
            {"id": "musa-folder", "name": "MUSA DEL PUERTO (AGO 2027)"},
            {"id": "distrito-folder", "name": "DISTRITO PUERTO (ENTREGA INMEDIATA)"},
        ]
        known = [
            {"slug": "thea", "name": "Thea"},
            {"slug": "musa-del-puerto", "name": "Musa del Puerto"},
            {"slug": "distrito-puerto", "name": "Distrito Puerto"},
        ]

        result = audit.classify_folder_content(dev, files, subfolders, known)

        self.assertEqual(result["state"], "shared_parent")
        self.assertEqual(result["direct_file_count"], 1)
        self.assertEqual(result["project_like_subfolder_count"], 3)
        self.assertEqual(
            {m["matches"][0]["slug"] for m in result["child_developments"]},
            {"thea", "musa-del-puerto", "distrito-puerto"},
        )

    def test_flags_nonempty_folder_without_project_data(self):
        result = audit.classify_folder_content(
            {"slug": "unknown", "name": "Unknown Development"},
            [_file("UBICACION PLAYA.png", "UBICACION PLAYA.png")],
            [],
            [],
        )

        self.assertEqual(result["state"], "content_mismatch")
        self.assertEqual(result["project_data_signal_count"], 0)

    def test_flags_project_data_for_another_known_development(self):
        result = audit.classify_folder_content(
            {"slug": "alpha", "name": "Alpha"},
            [_file("BETA BROCHURE.pdf", "BETA/BROCHURE/BETA BROCHURE.pdf"),
             _file("BETA PRICE LIST.pdf", "BETA/PRICES/BETA PRICE LIST.pdf")],
            [],
            [{"slug": "alpha", "name": "Alpha"},
             {"slug": "beta", "name": "Beta"}],
        )

        self.assertEqual(result["state"], "content_mismatch")
        self.assertEqual(result["other_known_projects"][0]["slug"], "beta")

    def test_accepts_project_data_in_a_single_project_folder(self):
        result = audit.classify_folder_content(
            {"slug": "thea", "name": "Thea"},
            [_file("ENGLISH - PRICES.pdf", "ENGLISH/2. LIST PRICE/ENGLISH - PRICES.pdf")],
            [{"id": "content", "name": "ENGLISH"}],
            [{"slug": "thea", "name": "Thea"}],
        )

        self.assertEqual(result["state"], "ok")
        self.assertEqual(result["project_data_signal_count"], 1)

    def test_generic_content_folders_are_not_sibling_projects(self):
        result = audit.classify_folder_content(
            {"slug": "thea", "name": "Thea"},
            [_file("THEA BROCHURE.pdf", "BROCHURE/THEA BROCHURE.pdf")],
            [
                {"id": "brochure", "name": "BROCHURE"},
                {"id": "english", "name": "ENGLISH"},
            ],
            [{"slug": "thea", "name": "Thea"}],
        )

        self.assertEqual(result["state"], "ok")
        self.assertEqual(result["project_like_subfolder_count"], 0)


if __name__ == "__main__":
    unittest.main()
