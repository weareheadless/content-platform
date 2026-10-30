# -*- coding: utf-8 -*-
"""Tests for deterministic sub-development detection.

The LLM structure classifier is NON-DETERMINISTIC — it sometimes misses
complete sub-developments in aggregate (developer) folders. The regex backstop
`_detect_sub_developments_deterministic` must reliably find them so a developer
folder is split into its properties regardless of LLM mood.
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import db, structure_classifier  # noqa: E402


def _f(name, path, mime="application/pdf"):
    return {"name": name, "path": path, "mimeType": mime}


class DeterministicSubDevTest(unittest.TestCase):
    def test_detects_complete_developments_in_aggregate_folder(self):
        files = [
            # Root-level file belongs to parent.
            _f("MAPA TULUM.pdf", "MAPA TULUM.pdf"),
            # Selva Alegría — complete (brochure + price list).
            _f("ENG_BROCHURE SELVA ALEGRÍA", "SELVA ALEGRÍA - REGIÓN 12/001.- BROCHURE/ENG_BROCHURE SELVA ALEGRÍA"),
            _f("LISTA DE PRECIOS", "SELVA ALEGRÍA - REGIÓN 12/002. LISTA DE PRECIOS/LISTA DE PRECIOS"),
            # Nativo — complete.
            _f("ENG_BROCHURE NATIVO.pdf", "NATIVO TULUM -REGIÓN 12/1. BROCHURE/ENG_BROCHURE NATIVO.pdf"),
            _f("PRICE LIST", "NATIVO TULUM -REGIÓN 12/2. LISTA DE PRECIOS/PRICE LIST"),
            # A doc-type folder (parent's own content) — NOT a sub-development.
            _f("brochure.pdf", "BROCHURE/brochure.pdf"),
            _f("precios.pdf", "PRECIOS/precios.pdf"),
        ]
        with mock.patch.object(db, "list_developments", return_value=[]):
            subs = structure_classifier._detect_sub_developments_deterministic(
                files, "agualuna")
        paths = {s["path"] for s in subs}
        self.assertIn("SELVA ALEGRÍA - REGIÓN 12", paths)
        self.assertIn("NATIVO TULUM -REGIÓN 12", paths)
        # Doc-type folders must NOT be detected.
        self.assertNotIn("BROCHURE", paths)
        self.assertNotIn("PRECIOS", paths)

    def test_matches_known_development(self):
        files = [
            _f("ENG_BROCHURE HIDEAWAYS.pdf", "HIDEAWAYS - REGIÓN 8/1. BROCHURE/ENG_BROCHURE HIDEAWAYS.pdf"),
            _f("PRICE LIST", "HIDEAWAYS - REGIÓN 8/2. LISTA DE PRECIOS/PRICE LIST"),
        ]
        with mock.patch.object(
            db, "list_developments",
            return_value=[{"name": "Hideaways", "slug": "hideaways"}]):
            subs = structure_classifier._detect_sub_developments_deterministic(
                files, "agualuna")
        self.assertEqual(len(subs), 1)
        self.assertEqual(subs[0]["matches_known"], "hideaways")

    def test_no_short_substring_false_positive(self):
        # 'hideaways' must NOT match a known dev named 'awa' (short substring).
        files = [
            _f("ENG_BROCHURE HIDEAWAYS.pdf", "HIDEAWAYS - REGIÓN 8/1. BROCHURE/ENG_BROCHURE HIDEAWAYS.pdf"),
            _f("PRICE LIST", "HIDEAWAYS - REGIÓN 8/2. LISTA DE PRECIOS/PRICE LIST"),
        ]
        with mock.patch.object(
            db, "list_developments",
            return_value=[{"name": "Awa", "slug": "awa"}]):
            subs = structure_classifier._detect_sub_developments_deterministic(
                files, "agualuna")
        self.assertEqual(subs[0]["matches_known"], None)

    def test_incomplete_folder_not_detected(self):
        # A folder with only a brochure (no price list) is not complete.
        files = [
            _f("ENG_BROCHURE.pdf", "SOME PROJECT/1. BROCHURE/ENG_BROCHURE.pdf"),
        ]
        with mock.patch.object(db, "list_developments", return_value=[]):
            subs = structure_classifier._detect_sub_developments_deterministic(
                files, "agualuna")
        self.assertEqual(subs, [])


class LlmAuthoritativeTest(unittest.TestCase):
    """The LLM structure design is authoritative; the deterministic backstop
    must NOT be merged on top of a good LLM answer (it polluted e.g. amaru
    with false-positive city folders)."""

    def test_llm_answer_not_polluted_by_deterministic(self):
        # LLM correctly finds the real developments (AKUA, NARAI, ...).
        llm_result = {
            "sub_developments": [
                {"name": "AKUA (ENTREGA INMEDIATA)",
                 "path": "1. TULUM/1. AKUA (ENTREGA INMEDIATA)",
                 "is_complete": True, "matches_known": "akua"},
                {"name": "NARAI (ENTREGA INMEDIATA)",
                 "path": "1. TULUM/4. NARAI (ENTREGA INMEDIATA)",
                 "is_complete": True, "matches_known": "narai"},
            ],
            "root_files_belong_to_parent": True,
            "main_documents": [],
            "flag_for_review": [],
        }
        files = [
            # City folders that the deterministic pass would wrongly flag as
            # sub-developments (they contain brochures + price lists).
            _f("Akua brochure.pdf", "1. TULUM/1. AKUA (ENTREGA INMEDIATA)/Akua brochure.pdf"),
            _f("AKUA INVENTARIO.pdf", "1. TULUM/1. AKUA (ENTREGA INMEDIATA)/AKUA INVENTARIO.pdf"),
            _f("Narai brochure.pdf", "1. TULUM/4. NARAI (ENTREGA INMEDIATA)/Narai brochure.pdf"),
            _f("Narai Lista de Precios.pdf", "1. TULUM/4. NARAI (ENTREGA INMEDIATA)/Narai Lista de Precios.pdf"),
            # A city folder with a brochure+price list that the deterministic
            # pass would wrongly detect as a sub-development.
            _f("x.pdf", "2. PLAYA DEL CARMEN/1. ANTHAR/x.pdf"),
            _f("y.pdf", "2. PLAYA DEL CARMEN/1. ANTHAR/y.pdf"),
        ]
        with mock.patch.object(
            structure_classifier, "classify_structure", return_value=llm_result
        ), mock.patch.object(db, "list_developments", return_value=[]):
            plan = structure_classifier.resolve_sub_developments(files, "amaru")
        paths = {s["path"] for s in plan["sub_developments"]}
        # The LLM's real developments are kept.
        self.assertIn("1. TULUM/1. AKUA (ENTREGA INMEDIATA)", paths)
        self.assertIn("1. TULUM/4. NARAI (ENTREGA INMEDIATA)", paths)
        # The deterministic backstop's false-positive city folder is NOT added.
        self.assertNotIn("2. PLAYA DEL CARMEN", paths)
        self.assertEqual(len(plan["sub_developments"]), 2)
        self.assertFalse(plan["fallback"])

    def test_deterministic_used_when_llm_fails(self):
        files = [
            _f("ENG_BROCHURE.pdf", "SELVA ALEGRÍA - REGIÓN 12/001.- BROCHURE/ENG_BROCHURE.pdf"),
            _f("LISTA DE PRECIOS", "SELVA ALEGRÍA - REGIÓN 12/002. LISTA DE PRECIOS/LISTA DE PRECIOS"),
        ]
        with mock.patch.object(
            structure_classifier, "classify_structure", return_value=None
        ), mock.patch.object(db, "list_developments", return_value=[]):
            plan = structure_classifier.resolve_sub_developments(files, "agualuna")
        self.assertEqual(len(plan["sub_developments"]), 1)
        self.assertEqual(plan["sub_developments"][0]["path"], "SELVA ALEGRÍA - REGIÓN 12")
        # fallback=False means deterministic found subs (it's the LLM-failure
        # path, but subs were still detected).
        self.assertFalse(plan["fallback"])


class SharedSubDevelopmentTest(unittest.TestCase):
    """create_sub_development / should_create_sub_development are the single
    source of truth shared by crawl and scanner."""

    def test_skips_parent_content_folder(self):
        sub = {"name": "BROCHURE BAIKAL", "path": "BROCHURE BAIKAL",
               "is_complete": True, "matches_known": None}
        should, reason = structure_classifier.should_create_sub_development("baikal", sub)
        self.assertFalse(should)
        self.assertIn("parent", reason)

    def test_skips_incomplete(self):
        sub = {"name": "SOME PROJECT", "path": "SOME PROJECT",
               "is_complete": False, "matches_known": None}
        should, _ = structure_classifier.should_create_sub_development("parent", sub)
        self.assertFalse(should)

    def test_incomplete_folder_files_fall_back_to_parent(self):
        files = [
            _f("root brochure.pdf", "root brochure.pdf"),
            _f("BIODIGESTOR-FICHA TECNICA.pdf", "SHANGRI-LA PROYECTO COMPLETO/BIODIGESTOR-FICHA TECNICA.pdf"),
            _f("LISTA EN PESOS.pdf", "SHANGRI-LA PROYECTO COMPLETO/LISTA EN PESOS.pdf"),
            _f("obra_2026.jpg", "SHANGRI-LA PROYECTO COMPLETO/obra_2026.jpg", "image/jpeg"),
        ]
        sub = {
            "name": "SHANGRI-LA PROYECTO COMPLETO",
            "path": "SHANGRI-LA PROYECTO COMPLETO",
            "is_complete": False,
            "matches_known": None,
        }
        parent_files = structure_classifier.parent_content_files(
            files, "shangri-la-villas", [sub],
        )
        self.assertEqual(
            {file["name"] for file in parent_files},
            {"root brochure.pdf", "BIODIGESTOR-FICHA TECNICA.pdf",
             "LISTA EN PESOS.pdf", "obra_2026.jpg"},
        )

    def test_skips_known_development(self):
        sub = {"name": "Hideaways", "path": "HIDEAWAYS",
               "is_complete": True, "matches_known": "hideaways"}
        should, _ = structure_classifier.should_create_sub_development("agualuna", sub)
        self.assertFalse(should)

    def test_creates_new_development(self):
        sub = {"name": "Villas Kaybe", "path": "1. TULUM/6. VILLAS KAYBE",
               "folder_id": "folder-villas-kaybe", "is_complete": True, "matches_known": None}
        with mock.patch.object(db, "get_development_by_name", return_value=None), \
             mock.patch.object(db, "get_development", return_value=None), \
             mock.patch.object(db, "slugify", side_effect=lambda n: n.lower().replace(" ", "-")), \
             mock.patch.object(db, "insert_development", return_value=True) as insert, \
             mock.patch.object(db, "add_drive_mapping") as mapping:
            slug = structure_classifier.create_sub_development("amaru", sub)
        self.assertEqual(slug, "villas-kaybe")
        insert.assert_called_once()
        self.assertEqual(insert.call_args[0][0]["source"], "sub_development")
        mapping.assert_called_once_with(
            "villas-kaybe", "folder-villas-kaybe",
            "https://drive.google.com/drive/folders/folder-villas-kaybe",
            mapping_state="proposed", folder_kind="unknown", source="sub_development",
        )


if __name__ == "__main__":
    unittest.main()
