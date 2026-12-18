# -*- coding: utf-8 -*-
"""Tests for the bounded READ -> WRITE -> CHECK flow.

No live model, network or catalog writes: every model call goes through a
patched ``llm_chain.chat`` and the full-run tests inject STEP 0 inputs.
"""
from __future__ import annotations

import builtins
import importlib.util
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mcp_server import read_write_check as rwc

SOURCE_ID = "doc-1"
SOURCE_TEXT = (
    "Proyecto Via 55. Torre residencial de 87 unidades en Ejido, Playa del Carmen. "
    "Desarrollado por Grupo Provisa. Tipologias: Suite Tipo A (Alba) - 1 Bedroom, "
    "Suite Tipo B (Mirlo) - 1 Bedroom, 2 Bedroom. Recamaras: 1 a 2. Banos: 1. "
    "Area: 35.4\n5 a 98.49 m2. Amenidades: alberca, gimnasio. "
    "Entrega: diciembre 2028. Pisos: 5. RAWDOC_ONLY_PASSAGE_XQZ."
)


def _quote(text, doc_id=SOURCE_ID):
    return {"quote": text, "document_id": doc_id}


def base_fact_sheet():
    return {
        "property_type": {"value": "Condo", "quotes": [_quote("Torre residencial")]},
        "unit_types": {
            "value": [
                {"value": "1 Bedroom", "quotes": [_quote("1 Bedroom")]},
                {"value": "2 Bedroom", "quotes": [_quote("2 Bedroom")]},
            ],
        },
        "bedrooms": {"value": [1, 2], "quotes": [_quote("Recamaras: 1 a 2")]},
        "bathrooms": {"value": [1, 1], "quotes": [_quote("Banos: 1")]},
        "size_m2": {
            "value": [35.45, 98.49],
            "basis": "interior",
            "quotes": [_quote("35.4\n5 a 98.49")],
        },
        "lot_area_m2": None,
        "parking": None,
        "delivery": {"value": "2028-12", "quotes": [_quote("diciembre 2028")]},
        "total_units": {"value": 87, "quotes": [_quote("87 unidades")]},
        "floors": {"value": 5, "quotes": [_quote("Pisos: 5")]},
        "zone": {"value": "Ejido", "quotes": [_quote("Ejido")]},
        "developer": {"value": "Grupo Provisa", "quotes": [_quote("Grupo Provisa")]},
        "amenities": {
            "value": [
                {"value": "alberca", "quotes": [_quote("alberca")]},
                {"value": "gimnasio", "quotes": [_quote("gimnasio")]},
            ],
        },
        "highlights": {
            "value": [
                {"value": "Torre residencial", "quotes": [_quote("Torre residencial")]},
            ],
        },
    }


def make_inputs(**overrides):
    stats = {
        "document_count": 1,
        "chars_total": len(SOURCE_TEXT),
        "chars_used": len(SOURCE_TEXT),
        "limit": rwc.MAX_SOURCE_CHARS,
        "truncated": False,
        "truncated_documents": [],
        "omitted_documents": [],
    }
    inputs = {
        "slug": "via-55",
        "identity": {
            "slug": "via-55", "name": "Via 55", "city": "Playa del Carmen",
            "zone": "Ejido", "listing_type": "Presale", "currency": "MXN",
        },
        "price_display": "$90,500 - $200,000 USD",
        "listing_type": "Presale",
        "rental": False,
        "sources": [{
            "document_id": SOURCE_ID,
            "drive_file_id": SOURCE_ID,
            "drive_name": "price.pdf",
            "doc_type": "price_list",
            "text": SOURCE_TEXT,
            "prompt_text": SOURCE_TEXT,
            "chars_total": len(SOURCE_TEXT),
            "chars_used": len(SOURCE_TEXT),
            "truncated": False,
            "normalized_text": rwc._norm_fold(SOURCE_TEXT),
        }],
        "source_stats": stats,
        "source_truncation": {
            "limit": rwc.MAX_SOURCE_CHARS,
            "document_count": 1,
            "chars_total": len(SOURCE_TEXT),
            "chars_used": len(SOURCE_TEXT),
            "truncated": False,
            "truncated_documents": [],
            "omitted_documents": [],
        },
    }
    inputs.update(overrides)
    return inputs


def en_blocks(description=None):
    return {
        "seo_title": "Via 55 | Condo in Playa del Carmen",
        "meta_description": "Via 55 is a 87-unit condo in Playa del Carmen.",
        "intro_html": (
            '<div style="text-align: center;"><h2>Via 55</h2>'
            "<p>Via 55 is a condo in Playa del Carmen.</p></div>"
        ),
        "description_html": description or (
            "<h2>Via 55</h2><p>Via 55 is an 87-unit residential development "
            "in Playa del Carmen.</p>"
        ),
    }


def es_blocks(description=None):
    return {
        "seo_title": "Via 55 | Departamento en Playa del Carmen",
        "meta_description": "Via 55 es un desarrollo de 87 unidades en Playa del Carmen.",
        "intro_html": (
            '<div style="text-align: center;"><h2>Via 55</h2>'
            "<p>Via 55 es un desarrollo en Playa del Carmen.</p></div>"
        ),
        "description_html": description or (
            "<h2>Via 55</h2><p>Via 55 es un desarrollo residencial de 87 "
            "unidades en Playa del Carmen.</p>"
        ),
    }


class _ChatMock:
    def __init__(self, fact_sheet=None, en=None, es=None, *, check=None,
                 recheck=None, rewrite=None):
        self.fact_sheet = fact_sheet if fact_sheet is not None else base_fact_sheet()
        self.en = en if en is not None else en_blocks()
        self.es = es if es is not None else es_blocks()
        self.check = check if check is not None else {"findings": []}
        self.recheck = recheck if recheck is not None else {"findings": []}
        self.rewrite = rewrite if rewrite is not None else {}
        self.prompts = []
        self.purposes = []
        self.timeouts = []

    def __call__(self, *, messages, payload=None, timeout=240.0, **kwargs):
        prompt = messages[0]["content"]
        self.prompts.append(prompt)
        self.timeouts.append(timeout)
        tag = prompt.split("]", 1)[0][1:]
        self.purposes.append(tag)
        if tag == "READ":
            answer = self.fact_sheet
        elif tag == "WRITE-EN+ES":
            answer = {"en": self.en, "es": self.es}
        elif tag == "WRITE-EN":
            answer = {"en": self.en}
        elif tag == "WRITE-ES":
            answer = {"es": self.es}
        elif tag == "CHECK":
            answer = self.check
        elif tag == "REWRITE":
            answer = self.rewrite if callable(self.rewrite) is False else self.rewrite(prompt)
        elif tag == "RECHECK":
            answer = self.recheck
        else:
            raise AssertionError(f"unexpected prompt tag {tag!r}")
        content = answer if isinstance(answer, str) else json.dumps(answer)
        response = {"choices": [{"message": {"content": content}}]}
        provider = SimpleNamespace(name="mock", model="mock-v4.1-flash")
        return response, provider


class ReadWriteCheckTests(unittest.TestCase):
    def _run(self, mock_chat, inputs=None, ceiling=4000):
        with patch.object(rwc.llm_chain, "chat", side_effect=mock_chat), \
                patch.object(rwc.llm_chain, "output_ceiling", return_value=ceiling):
            return rwc.run("via-55", _inputs=inputs or make_inputs())

    def test_wrapped_decimal_quote_verifies_and_bad_quotes_drop(self):
        raw = {
            "size_m2": {
                "value": [35.45, 98.49],
                "basis": "interior",
                "quotes": [_quote("35.4\n5 a 98.49")],
            },
            "property_type": {
                "value": "Penthouse",
                "quotes": [_quote("Penthouse inexistente")],
            },
            "total_units": {"value": 999, "quotes": [_quote("87 unidades")]},
            "bathrooms": {"value": [1, 1], "quotes": [_quote("Banos: 1")]},
        }
        sources = [{
            "document_id": SOURCE_ID, "name": "price.pdf", "type": "price_list",
            "text": SOURCE_TEXT,
        }]
        verified, rejected = rwc.verify_fact_sheet(raw, sources)
        self.assertEqual(verified["size_m2"]["value"], [35.45, 98.49])
        self.assertEqual(verified["size_m2"]["basis"], "interior")
        self.assertEqual(verified["bathrooms"]["value"], [1, 1])
        self.assertIsNone(verified["property_type"])
        self.assertIsNone(verified["total_units"])
        reasons = {(item["field"], item["reason"]) for item in rejected}
        self.assertTrue(any(field == "property_type" and "not found" in reason
                            for field, reason in reasons))
        self.assertTrue(any(field == "total_units" and "number 999" in reason
                            for field, reason in reasons))

    def test_quote_relocated_to_source_document_that_contains_it(self):
        sources = [
            {"document_id": "doc-a", "name": "spec.pdf", "type": "technical_specs",
             "text": "Especificaciones tecnicas. Recamaras: 2."},
            {"document_id": "doc-b", "name": "inventory.pdf", "type": "brochure",
             "text": "MAIA Inventario: Departamento de 20 m2."},
        ]
        raw = {"size_m2": {"value": 20, "quotes": [_quote("20 m2", "doc-a")]}}
        verified, rejected = rwc.verify_fact_sheet(raw, sources)
        self.assertEqual(rejected, [])
        quotes = verified["size_m2"]["quotes"]
        self.assertEqual(quotes[0]["document_id"], "doc-b")
        self.assertEqual(quotes[0]["relocated_from"], "doc-a")
        self.assertEqual(quotes[0]["quote"], "20 m2")

    def test_quote_absent_from_all_sources_still_rejected(self):
        sources = [
            {"document_id": "doc-a", "name": "spec.pdf", "type": "technical_specs",
             "text": "Especificaciones tecnicas. Recamaras: 2."},
            {"document_id": "doc-b", "name": "inventory.pdf", "type": "brochure",
             "text": "MAIA Inventario: Departamento de 20 m2."},
        ]
        raw = {"size_m2": {
            "value": 20, "quotes": [_quote("Departamento de 99 m2", "doc-a")]}}
        verified, rejected = rwc.verify_fact_sheet(raw, sources)
        self.assertIsNone(verified["size_m2"])
        self.assertTrue(any("not found in document doc-a" in item["reason"]
                            for item in rejected))

    def test_quote_found_in_named_document_is_unchanged(self):
        sources = [
            {"document_id": "doc-a", "name": "spec.pdf", "type": "technical_specs",
             "text": "Especificaciones tecnicas. Departamento de 20 m2."},
            {"document_id": "doc-b", "name": "inventory.pdf", "type": "brochure",
             "text": "MAIA Inventario: Departamento de 20 m2."},
        ]
        raw = {"size_m2": {"value": 20, "quotes": [_quote("20 m2", "doc-b")]}}
        verified, rejected = rwc.verify_fact_sheet(raw, sources)
        self.assertEqual(rejected, [])
        quotes = verified["size_m2"]["quotes"]
        self.assertEqual(quotes[0]["document_id"], "doc-b")
        self.assertNotIn("relocated_from", quotes[0])

    def test_amenity_attributed_to_another_development_is_dropped(self):
        raw = {
            "amenities": {
                "value": [
                    {"value": "alberca", "quotes": [_quote("alberca")]},
                    {"value": "helipuerto",
                     "quotes": [_quote("helipuerto en Proyecto Otro")]},
                ],
            },
        }
        sources = [{"document_id": SOURCE_ID, "text": SOURCE_TEXT}]
        verified, rejected = rwc.verify_fact_sheet(raw, sources)
        self.assertEqual(verified["amenities"]["value"], ["alberca"])
        self.assertTrue(any(item.get("item") == "helipuerto"
                            for item in rejected))

    def test_null_fact_na_nd_and_bathrooms_single_value(self):
        raw = {
            "bathrooms": {"value": [1, 1], "quotes": [_quote("Banos: 1")]},
            "bedrooms": {"value": [2, 3], "quotes": [_quote("87 unidades")]},
        }
        sources = [{"document_id": SOURCE_ID, "text": SOURCE_TEXT}]
        verified, rejected = rwc.verify_fact_sheet(raw, sources)
        self.assertIsNone(verified["size_m2"])
        self.assertIsNone(verified["parking"])
        self.assertIsNone(verified["bedrooms"])
        self.assertTrue(rejected)
        rows = rwc.render_spec_rows(verified)
        en = {row["label"]: row["value"] for row in rows["en"]}
        es = {row["label"]: row["value"] for row in rows["es"]}
        self.assertEqual(en["Area"], "N/A")
        self.assertEqual(es["Área"], "N/D")
        self.assertEqual(en["Bathrooms"], "1")
        self.assertEqual(es["Baños"], "1")
        self.assertEqual(en["Garage Spaces"], "N/A")
        self.assertEqual(es["Estacionamientos"], "N/D")
        self.assertEqual(en["Delivery"], "N/A")
        self.assertEqual(es["Entrega"], "N/D")
        amenities_en = rwc._amenities_html(verified, rows, "en")
        amenities_es = rwc._amenities_html(verified, rows, "es")
        self.assertIn("N/A", amenities_en)
        self.assertIn("N/D", amenities_es)

    def test_code_number_check_flags_invented_number(self):
        raw = {"size_m2": {"value": [35.45, 98.49], "quotes": [_quote("35.4\n5 a 98.49")]}}
        verified, _ = rwc.verify_fact_sheet(
            raw, [{"document_id": SOURCE_ID, "text": SOURCE_TEXT}])
        bundle = {
            "seo_title": "Via 55 | Condo",
            "meta_description": "Via 55 is a condo.",
            "intro_html": "<p>Via 55 is a condo.</p>",
            "description_html": "<p>This home has 9876 m² of marble floors.</p>",
            "es": {
                "seo_title": "Via 55", "meta_description": "",
                "intro_html": "<p>Via 55 es un departamento.</p>",
                "description_html": "<p>Via 55 es un departamento.</p>",
            },
        }
        identity = make_inputs()["identity"]
        findings = rwc.code_number_findings(
            bundle, verified, identity, make_inputs()["price_display"])
        self.assertTrue(any(
            item["block"] == "description_html" and "9876" in item["problem"]
            for item in findings))

    def test_run_clean_writer_prompt_has_no_documents_or_rejected_values(self):
        raw = base_fact_sheet()
        raw["amenities"] = {
            "value": [
                {"value": "alberca", "quotes": [_quote("alberca")]},
                {"value": "REJECTED_AMENITY_XYZ",
                 "quotes": [_quote("REJECTED_AMENITY_XYZ")]},
            ],
        }
        mock = _ChatMock(fact_sheet=raw)
        result = self._run(mock)
        self.assertEqual(result["status"], "ok", result["errors"])
        self.assertEqual(result["model_calls"]["count"], 3)
        self.assertTrue(any(item.get("item") == "REJECTED_AMENITY_XYZ"
                            for item in result["rejected"]))
        writer_prompts = [prompt for prompt, tag in zip(mock.prompts, mock.purposes)
                          if tag.startswith("WRITE")]
        self.assertEqual(len(writer_prompts), 1)
        writer_prompt = writer_prompts[0]
        self.assertNotIn("RAWDOC_ONLY_PASSAGE_XQZ", writer_prompt)
        self.assertNotIn("REJECTED_AMENITY_XYZ", writer_prompt)
        self.assertIn("alberca", writer_prompt)
        # Verification used the wrapped decimal and the single bathroom.
        self.assertEqual(result["verified_facts"]["size_m2"]["value"], [35.45, 98.49])
        en_rows = {row["label"]: row["value"] for row in result["spec_rows"]["en"]}
        self.assertEqual(en_rows["Bathrooms"], "1")
        self.assertIn("Via 55", result["bundle"]["seo_title"])
        self.assertIn("Alberca" if False else "alberca",
                      result["bundle"]["amenities_html"])

    def test_fact_suspicion_is_audited_only_and_causes_no_extra_call(self):
        fact = {"findings": [{
            "block": "description_html",
            "sentence": "Via 55 is an 87-unit residential development in Playa del Carmen.",
            "problem": "the factual area may be wrong",
            "kind": "fact_suspicion",
        }]}
        mock = _ChatMock(check=fact)
        result = self._run(mock)
        self.assertEqual(result["status"], "ok", result["errors"])
        self.assertEqual(result["model_calls"]["count"], 3)
        self.assertEqual(mock.purposes, ["READ", "WRITE-EN+ES", "CHECK"])
        self.assertEqual(len(result["audit"]), 1)
        self.assertEqual(result["audit"][0]["kind"], "fact_suspicion")
        self.assertNotIn("REWRITE", mock.purposes)
        self.assertEqual(result["removed_sentences"], [])

    def test_sentence_still_flagged_after_rewrite_is_removed(self):
        bad_sentence = "An invented sentence about marble floors."
        description = ("<h2>Via 55</h2><p>Via 55 is an 87-unit development in "
                       f"Playa del Carmen. {bad_sentence}</p>")
        finding = {
            "block": "description_html", "sentence": bad_sentence,
            "problem": "unsupported sentence", "kind": "prose",
        }
        mock = _ChatMock(
            en=en_blocks(description=description),
            es=es_blocks(),
            check={"findings": [finding]},
            rewrite={"description_html": description},  # rewrite kept the sentence
            recheck={"findings": [finding]},
        )
        result = self._run(mock)
        self.assertEqual(result["status"], "ok", result["errors"])
        self.assertEqual(result["model_calls"]["count"], 5)
        self.assertEqual(mock.purposes,
                         ["READ", "WRITE-EN+ES", "CHECK", "REWRITE", "RECHECK"])
        self.assertNotIn(bad_sentence, result["bundle"]["description_html"])
        self.assertTrue(any(bad_sentence in item
                            for item in result["removed_sentences"]))
        self.assertTrue(any(item["block"] == "description_html"
                            for item in result["removals"]))

    def test_split_write_uses_six_calls_at_most(self):
        bad_sentence = "An invented sentence about marble floors."
        description = ("<h2>Via 55</h2><p>Via 55 is an 87-unit development in "
                       f"Playa del Carmen. {bad_sentence}</p>")
        finding = {
            "block": "description_html", "sentence": bad_sentence,
            "problem": "unsupported sentence", "kind": "prose",
        }
        mock = _ChatMock(
            en=en_blocks(description=description),
            es=es_blocks(),
            check={"findings": [finding]},
            rewrite={"description_html": description},
            recheck={"findings": []},
        )
        with patch.object(rwc, "MAX_OUTPUT_TOKENS", 1000):
            result = self._run(mock)
        self.assertEqual(result["status"], "ok", result["errors"])
        self.assertEqual(result["model_calls"]["count"], 6)
        self.assertEqual(mock.purposes,
                         ["READ", "WRITE-EN", "WRITE-ES", "CHECK",
                          "REWRITE", "RECHECK"])

    def test_rental_listing_refused_without_model_call(self):
        mock = _ChatMock()
        inputs = make_inputs(
            listing_type="Rental",
            rental=True,
            identity={**make_inputs()["identity"], "listing_type": "Rental"},
        )
        result = self._run(mock, inputs=inputs)
        self.assertEqual(result["status"], "refused")
        self.assertTrue(any("rental" in error.casefold()
                            for error in result["errors"]))
        self.assertEqual(result["model_calls"]["count"], 0)
        self.assertEqual(mock.prompts, [])

    def test_module_performs_no_writes(self):
        real_open = builtins.open
        real_io_open = io.open

        def guarded_open(file, mode="r", *args, **kwargs):
            if any(flag in str(mode) for flag in ("w", "a", "x", "+")):
                raise AssertionError(f"write-mode open attempted: {file} {mode}")
            return real_open(file, mode, *args, **kwargs)

        def guarded_io_open(file, mode="r", *args, **kwargs):
            if any(flag in str(mode) for flag in ("w", "a", "x", "+")):
                raise AssertionError(f"write-mode io.open attempted: {file} {mode}")
            return real_io_open(file, mode, *args, **kwargs)

        def forbidden_connect(*args, **kwargs):
            raise AssertionError("run() opened sqlite inside the module")

        mock = _ChatMock()
        with patch.object(rwc.llm_chain, "chat", side_effect=mock), \
                patch.object(rwc.llm_chain, "output_ceiling", return_value=4000), \
                patch.object(builtins, "open", side_effect=guarded_open), \
                patch.object(io, "open", side_effect=guarded_io_open), \
                patch.object(sqlite3, "connect", side_effect=forbidden_connect):
            result = rwc.run("via-55", _inputs=make_inputs())
        self.assertEqual(result["status"], "ok", result["errors"])

    def test_invalid_read_json_is_reasked_once_then_fails(self):
        mock = _ChatMock(fact_sheet="not valid json")
        result = self._run(mock)
        self.assertEqual(result["status"], "failed")
        self.assertIsNone(result["bundle"])
        self.assertEqual(result["model_calls"]["count"], 2)
        self.assertEqual(mock.purposes, ["READ", "READ"])  # mock tag ignores retry text
        self.assertTrue(any("invalid JSON" in error for error in result["errors"]))

    def test_load_inputs_readonly_orders_documents_and_filters(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "catalog.db"
            price_txt = root / "price.txt"
            brochure_txt = root / "brochure.txt"
            price_txt.write_text("PRICE LIST 100 USD " + "x" * 40, encoding="utf-8")
            brochure_txt.write_text("BROCHURE TEXT", encoding="utf-8")
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                """CREATE TABLE developments (
                   slug TEXT PRIMARY KEY, name TEXT, location TEXT, zone TEXT,
                   status TEXT, property_type TEXT, price_range TEXT,
                   listing_type TEXT)""")
            conn.execute(
                """CREATE TABLE documents (
                   id INTEGER PRIMARY KEY, dev_slug TEXT, drive_file_id TEXT,
                   drive_name TEXT, doc_type TEXT, doc_type_override TEXT,
                   text_path TEXT, publicly_shareable INTEGER,
                   relevance TEXT, is_real_estate INTEGER, md5 TEXT,
                   modified_time TEXT)""")
            conn.execute(
                """CREATE TABLE publication_revisions (
                   id INTEGER PRIMARY KEY, dev_slug TEXT, target TEXT,
                   status TEXT, draft_revision INTEGER, payload_json TEXT,
                   generated_content_json TEXT)""")
            conn.execute(
                "INSERT INTO developments VALUES (?,?,?,?,?,?,?,?)",
                ("fixture", "Fixture", "Tulum", "Region 15", "Presale",
                 "Condo", "$100,000 USD", "Presale"))
            docs = [
                ("b1", "brochure.pdf", "brochure", None, str(brochure_txt), 1, None, 1),
                ("p1", "price.pdf", "price_list", None, str(price_txt), 1, None, 1),
                ("bad1", "unshared.pdf", "price_list", None, str(price_txt), 0, None, 1),
                ("bad2", "mismatch.pdf", "price_list", None, str(price_txt), 1, "mismatch", 1),
                ("bad3", "notre.pdf", "brochure", None, str(price_txt), 1, None, 0),
            ]
            for idx, row in enumerate(docs, 1):
                conn.execute(
                    """INSERT INTO documents (id, dev_slug, drive_file_id,
                       drive_name, doc_type, doc_type_override, text_path,
                       publicly_shareable, relevance, is_real_estate, md5,
                       modified_time) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (idx, "fixture", *row, None, None))
            payload = {
                "development": {"name": "Fixture", "location": "Tulum",
                                "zone": "Region 15", "status": "Presale"},
                "structured": {"currency": "USD", "price_range": "$100,000 USD",
                               "listing_type": "Presale"},
            }
            generated = {"es": {"price_display": "$195,000 USD"}}
            conn.execute(
                """INSERT INTO publication_revisions
                   (id, dev_slug, target, status, draft_revision, payload_json,
                    generated_content_json)
                   VALUES (1, ?, 'mcp', 'succeeded', 1, ?, ?)""",
                ("fixture", json.dumps(payload), json.dumps(generated)))
            conn.commit()
            conn.close()

            real_connect = sqlite3.connect
            seen_uris = []

            def guarded_connect(database, *args, **kwargs):
                seen_uris.append(str(database))
                if "mode=ro" not in str(database):
                    raise AssertionError(f"non read-only sqlite connect: {database}")
                return real_connect(database, *args, **kwargs)

            with patch.object(rwc.config, "CATALOG_DB", db_path), \
                    patch.object(rwc.wix_content, "listed_price_display",
                                 side_effect=AssertionError("catalog price read")), \
                    patch.object(rwc.wix_content, "usd_price_display",
                                 side_effect=AssertionError("catalog price read")), \
                    patch.object(sqlite3, "connect", side_effect=guarded_connect):
                inputs = rwc.load_inputs("fixture")
            self.assertTrue(any("mode=ro" in uri for uri in seen_uris))
            # load_inputs never derives a display from the catalog or a frozen
            # revision; the verified availability snapshot decides it later.
            self.assertIsNone(inputs["price_display"])
            self.assertEqual(inputs["identity"]["city"], "Tulum")
            names = [source["drive_name"] for source in inputs["sources"]]
            self.assertEqual(names, ["price.pdf", "brochure.pdf"])
            self.assertEqual(inputs["source_stats"]["document_count"], 2)
            self.assertFalse(inputs["source_stats"]["truncated"])

            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "UPDATE publication_revisions SET generated_content_json=NULL")
            conn.commit()
            conn.close()
            with patch.object(rwc.config, "CATALOG_DB", db_path):
                fallback = rwc.load_inputs("fixture")
            self.assertIsNone(fallback["price_display"])

    def test_readable_document_rule_and_priority_order(self):
        rows = [
            {"drive_file_id": "a", "drive_name": "unshared.pdf", "doc_type": "price_list",
             "publicly_shareable": 0, "text_path": "/nonexistent"},
            {"drive_file_id": "b", "drive_name": "mismatch.pdf", "doc_type": "price_list",
             "publicly_shareable": 1, "relevance": "mismatch"},
            {"drive_file_id": "c", "drive_name": "notreal.pdf", "doc_type": "brochure",
             "publicly_shareable": 1, "is_real_estate": 0},
        ]
        sources, stats = rwc._read_sources_from_rows("x", rows)
        self.assertEqual(sources, [])
        self.assertEqual(stats["document_count"], 0)


    def test_delivery_shape_verifies_renders_en_es_and_accepts_old_string(self):
        source_text = (
            "Entrega Verano 2025. Entrega DIC 2027. Entrega Q4 2027. "
            "Delivery 2026. Entrega inmediata. MAYO 2027.")
        sources = [{"document_id": SOURCE_ID, "text": source_text}]
        cases = [
            (
                {"immediate": False, "year": 2027, "month": 12,
                 "quarter": None, "season": None},
                "DIC 2027",
                {"immediate": False, "year": 2027, "month": 12,
                 "quarter": None, "season": None},
                "December 2027", "diciembre 2027",
            ),
            (
                {"immediate": False, "year": 2027, "month": None,
                 "quarter": 4, "season": None},
                "Q4 2027",
                {"immediate": False, "year": 2027, "month": None,
                 "quarter": 4, "season": None},
                "Q4 2027", "4T 2027",
            ),
            (
                {"immediate": False, "year": 2025, "month": None,
                 "quarter": None, "season": "summer"},
                "Verano 2025",
                {"immediate": False, "year": 2025, "month": None,
                 "quarter": None, "season": "summer"},
                "Summer 2025", "verano 2025",
            ),
            (
                {"immediate": False, "year": 2026, "month": None,
                 "quarter": None, "season": None},
                "Delivery 2026",
                {"immediate": False, "year": 2026, "month": None,
                 "quarter": None, "season": None},
                "2026", "2026",
            ),
            (
                {"immediate": True, "year": None, "month": None,
                 "quarter": None, "season": None},
                "Entrega inmediata",
                {"immediate": True, "year": None, "month": None,
                 "quarter": None, "season": None},
                "Immediate", "Inmediata",
            ),
            (
                "2027-05",
                "MAYO 2027",
                {"immediate": False, "year": 2027, "month": 5,
                 "quarter": None, "season": None},
                "May 2027", "mayo 2027",
            ),
        ]
        for raw_value, quote_text, expected_shape, en_text, es_text in cases:
            verified, rejected = rwc.verify_fact_sheet(
                {"delivery": {"value": raw_value,
                              "quotes": [_quote(quote_text)]}},
                sources,
            )
            self.assertEqual(rejected, [], (raw_value, rejected))
            self.assertEqual(verified["delivery"]["value"], expected_shape)
            facts = {"delivery": verified["delivery"]}
            rows = rwc.render_spec_rows(facts)
            en = {row["label"]: row["value"] for row in rows["en"]}
            es = {row["label"]: row["value"] for row in rows["es"]}
            self.assertEqual(en["Delivery"], en_text)
            self.assertEqual(es["Entrega"], es_text)
            view = rwc._unverified_rejected_defaults(facts)
            self.assertEqual(view["delivery"], {"en": en_text, "es": es_text})
            writer_prompt = rwc._write_prompt({}, None, facts, ["en", "es"])
            self.assertIn(en_text, writer_prompt)
            self.assertIn(es_text, writer_prompt)

    def test_delivery_rejects_missing_year_immediacy_or_invalid_shape(self):
        sources = [{"document_id": SOURCE_ID,
                    "text": "Delivery 2026. Entrega inmediata. DIC 2027."}]
        base = {"immediate": False, "year": 2027, "month": None,
                "quarter": None, "season": None}
        verified, rejected = rwc.verify_fact_sheet(
            {"delivery": {"value": base,
                          "quotes": [_quote("Delivery 2026")]}}, sources)
        self.assertIsNone(verified["delivery"])
        self.assertIn("number 2027 not in any valid quote",
                      rejected[0]["reason"])
        verified, rejected = rwc.verify_fact_sheet(
            {"delivery": {"value": {"immediate": True, "year": None,
                                    "month": None, "quarter": None,
                                    "season": None},
                          "quotes": [_quote("Delivery 2026")]}}, sources)
        self.assertIsNone(verified["delivery"])
        self.assertIn("immediate", rejected[0]["reason"].casefold())
        verified, rejected = rwc.verify_fact_sheet(
            {"delivery": {"value": {"immediate": False, "year": 2027,
                                    "month": 13, "quarter": None,
                                    "season": None},
                          "quotes": [_quote("DIC 2027")]}}, sources)
        self.assertIsNone(verified["delivery"])
        self.assertIn("month 13 out of range", rejected[0]["reason"])

    def test_parking_is_per_unit_guard_and_basis_note(self):
        source_text = ("2 cajones por unidad. 44 cajones en total. "
                       "14 a 42 cajones. 12 cajones.")
        sources = [{"document_id": SOURCE_ID, "text": source_text}]
        verified, rejected = rwc.verify_fact_sheet({
            "parking": {
                "value": [2, 2], "basis": "per_unit",
                "quotes": [_quote("2 cajones por unidad")],
            },
        }, sources)
        self.assertEqual(rejected, [])
        self.assertEqual(verified["parking"]["value"], [2, 2])
        self.assertEqual(verified["parking"]["basis"], "per_unit")
        view = rwc._unverified_rejected_defaults(verified)
        self.assertEqual(view["parking_basis"], "per_unit")
        rows = rwc.render_spec_rows(verified)
        en = {row["label"]: row["value"] for row in rows["en"]}
        self.assertEqual(en["Garage Spaces"], "2")

        for value, quote_text in (
            ([44, 44], "44 cajones en total"),
            ([14, 42], "14 a 42 cajones"),
            ([12, 12], "12 cajones"),
        ):
            verified, rejected = rwc.verify_fact_sheet({
                "parking": {"value": value, "basis": "total",
                            "quotes": [_quote(quote_text)]},
            }, sources)
            self.assertIsNone(verified["parking"])
            self.assertTrue(any(
                item["field"] == "parking"
                and "not a per-unit count" in item["reason"]
                for item in rejected), rejected)
            rows = rwc.render_spec_rows(verified)
            en = {row["label"]: row["value"] for row in rows["en"]}
            self.assertEqual(en["Garage Spaces"], "N/A")

    def test_read_prompt_states_delivery_parking_and_lot_area_rules(self):
        prompt = rwc._read_prompt("Example", [{
            "document_id": SOURCE_ID, "drive_name": "doc.pdf",
            "doc_type": "brochure", "prompt_text": "source text",
        }])
        self.assertIn('"quarter": 1-4', prompt)
        self.assertIn('"season": "spring"|"summer"|"autumn"|"winter"', prompt)
        self.assertIn("most precise the source gives, never more", prompt)
        self.assertIn("assigned per unit", prompt)
        self.assertIn("Building-wide or total project parking counts", prompt)
        self.assertIn("not this field", prompt)
        self.assertIn("parking also has a \"basis\" note", prompt)
        self.assertIn("lot_area_m2 is the land/lot area of an individual "
                      "house, villa or lot unit", prompt)
        self.assertIn("whole condominium project", prompt)

    def test_delivery_plain_strings_parse_to_shape(self):
        source_text = (
            "Entrega: dic-2027. Fin de obra 15/11/2027. Q4 2027. "
            "Verano 2025. Delivery 2026. Entrega inmediata. 2027-12. "
            "Dec-2027. 4T 2027. Otoño 2026. 15 de noviembre de 2027.")
        sources = [{"document_id": SOURCE_ID, "text": source_text}]
        cases = [
            ("2027-12", "2027-12", 2027, 12, None, None, False),
            ("dic-2027", "dic-2027", 2027, 12, None, None, False),
            ("Dec-2027", "Dec-2027", 2027, 12, None, None, False),
            ("Q4 2027", "Q4 2027", 2027, None, 4, None, False),
            ("4T 2027", "4T 2027", 2027, None, 4, None, False),
            ("Verano 2025", "Verano 2025", 2025, None, None, "summer", False),
            ("Otoño 2026", "Otoño 2026", 2026, None, None, "autumn", False),
            ("2026", "Delivery 2026", 2026, None, None, None, False),
            ("Inmediata", "Entrega inmediata", None, None, None, None, True),
            ("15/11/2027", "15/11/2027", 2027, 11, None, None, False),
            ("15 de noviembre de 2027", "15 de noviembre de 2027",
             2027, 11, None, None, False),
        ]
        for (raw_value, quote_text, year, month, quarter, season,
             immediate) in cases:
            verified, rejected = rwc.verify_fact_sheet(
                {"delivery": {"value": raw_value,
                              "quotes": [_quote(quote_text)]}},
                sources,
            )
            self.assertEqual(rejected, [], (raw_value, rejected))
            self.assertEqual(verified["delivery"]["value"], {
                "immediate": immediate, "year": year, "month": month,
                "quarter": quarter, "season": season,
            }, raw_value)

    def test_read_prompt_has_delivery_example_area_and_bathroom_rules(self):
        prompt = rwc._read_prompt("Example", [{
            "document_id": SOURCE_ID, "drive_name": "doc.pdf",
            "doc_type": "brochure", "prompt_text": "source text",
        }])
        self.assertIn(
            '{"delivery": {"value": {"immediate": false, "year": 2027, '
            '"month": 12, "quarter": null, "season": null}, "quotes":',
            prompt)
        self.assertIn("handover/completion date", prompt)
        self.assertIn("not a sales start or construction start date", prompt)
        self.assertIn("interior_m2", prompt)
        self.assertIn("TOTAL area per unit including terraces/balconies", prompt)
        self.assertIn("Exclude commercial locales, common areas, lots", prompt)
        self.assertIn("never be used for the Area row", prompt)
        self.assertIn("baño, baños, ½ baño, medio baño", prompt)
        self.assertIn("Half baths count as 0.5", prompt)
        self.assertIn("shortest exact passage", prompt)
        self.assertIn("character-for-character", prompt)

    def test_interior_m2_is_separate_from_total_area_row(self):
        source_text = (
            "Total: 88.39 a 191.51 m2. Interior: 49.04 a 97.42 m2.")
        sources = [{"document_id": SOURCE_ID, "text": source_text}]
        verified, rejected = rwc.verify_fact_sheet({
            "size_m2": {
                "value": [88.39, 191.51], "basis": "total",
                "quotes": [_quote("Total: 88.39 a 191.51 m2")],
            },
            "interior_m2": {
                "value": [49.04, 97.42],
                "quotes": [_quote("Interior: 49.04 a 97.42 m2")],
            },
        }, sources)
        self.assertEqual(rejected, [])
        self.assertEqual(verified["size_m2"]["value"], [88.39, 191.51])
        self.assertEqual(verified["size_m2"]["basis"], "total")
        self.assertEqual(verified["interior_m2"]["value"], [49.04, 97.42])
        rows = rwc.render_spec_rows(verified)
        en = {row["label"]: row["value"] for row in rows["en"]}
        self.assertEqual(en["Area"], "88.39–191.51 m²")
        self.assertNotIn("49.04", en["Area"])
        view = rwc._unverified_rejected_defaults(verified)
        self.assertEqual(view["interior_m2"], [49.04, 97.42])
        writer_prompt = rwc._write_prompt({}, None, verified, ["en", "es"])
        self.assertIn("interior_m2", writer_prompt)
        self.assertIn("49.04", writer_prompt)

    def test_bathrooms_half_bath_verification_and_raw_read_saved(self):
        source_text = (
            "Tipologia B: 2 recámaras, 2 baños y medio. "
            "Estudio: ½ baño. Otro: 1 ½ baño.")
        sources = [{"document_id": SOURCE_ID, "text": source_text}]
        for value, quote_text in (
            ([2.5, 2.5], "2 baños y medio"),
            ([0.5, 0.5], "½ baño"),
            ([1.5, 1.5], "1 ½ baño"),
        ):
            verified, rejected = rwc.verify_fact_sheet({
                "bathrooms": {"value": value, "quotes": [_quote(quote_text)]},
            }, sources)
            self.assertEqual(rejected, [], (value, rejected))
            self.assertEqual(verified["bathrooms"]["value"], value)

        raw = base_fact_sheet()
        raw["bathrooms"] = {
            "value": [1, 2],
            "quotes": [_quote("Banos: 1 o 2 (paraphrased)")],
        }
        result = self._run(_ChatMock(fact_sheet=raw))
        self.assertEqual(result["status"], "ok", result["errors"])
        self.assertTrue(any(item.get("field") == "bathrooms"
                            for item in result["rejected"]))
        self.assertIn("bathrooms", result["raw_read"])
        self.assertIn("Banos: 1 o 2 (paraphrased)", result["raw_read"])

    def test_dry_run_repeat_writes_run_files_and_stability(self):
        script_path = (Path(__file__).resolve().parent.parent
                       / "scripts" / "dry_run_read_write_check.py")
        spec = importlib.util.spec_from_file_location(
            "dry_run_read_write_check_repeat_test", script_path)
        script = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(script)

        def result(area, bathrooms):
            return {
                "slug": "repeat-slug", "status": "ok",
                "spec_rows": {
                    "en": [
                        {"label": "Area", "value": area},
                        {"label": "Bathrooms", "value": bathrooms},
                    ],
                    "es": [],
                },
                "errors": [],
                "model_calls": {"count": 3, "provider": None,
                                "providers": [], "durations": [],
                                "calls": []},
            }

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            stdout = io.StringIO()
            with patch.object(script.rwc, "run",
                              side_effect=[
                                  result("50–100 m²", "1"),
                                  result("60–100 m²", "1"),
                              ]), \
                    patch.object(script, "load_current",
                                 return_value={"available": False,
                                               "note": "none"}), \
                    redirect_stdout(stdout):
                status = script.main([
                    "--slugs", "repeat-slug", "--out", str(out_dir),
                    "--repeat", "2", "--parallel", "1"])
            self.assertEqual(status, 0)
            self.assertTrue((out_dir / "repeat-slug.run1.json").exists())
            self.assertTrue((out_dir / "repeat-slug.run2.json").exists())
            self.assertFalse((out_dir / "repeat-slug.json").exists())
            stability = json.loads(
                (out_dir / "stability.json").read_text(encoding="utf-8"))
            entry = stability["repeat-slug"]
            self.assertEqual(entry["runs"], 2)
            self.assertTrue(entry["status"]["agree"])
            self.assertEqual(entry["spec_fields"]["Area"]["values"],
                             ["50–100 m²", "60–100 m²"])
            self.assertFalse(entry["spec_fields"]["Area"]["agree"])
            self.assertEqual(entry["spec_fields"]["Bathrooms"]["values"],
                             ["1", "1"])
            self.assertTrue(entry["spec_fields"]["Bathrooms"]["agree"])
            self.assertFalse(entry["all_spec_fields_agree"])

    def test_decimal_comma_and_dot_number_readings_match_quotes(self):
        self.assertEqual(rwc._to_float("53,81"), 53.81)
        self.assertEqual(rwc._to_float("1,250"), 1250)
        self.assertEqual(rwc._to_float("1.250,50"), 1250.5)
        self.assertEqual(rwc._to_float("120.27"), 120.27)
        self.assertEqual(rwc._numbers_in("1.250,50"), [1250.5])
        source_text = ("Área 53,81 m2. Otra 1,250 m2. "
                       "Otra 1.250,50 m2. Otra 120.27 m2.")
        sources = [{"document_id": SOURCE_ID, "text": source_text}]
        cases = [
            ([53.81, 53.81], "53,81 m2"),
            ([1250, 1250], "1,250 m2"),
            ([1.25, 1.25], "1,250 m2"),
            ([1250.5, 1250.5], "1.250,50 m2"),
            ([120.27, 120.27], "120.27 m2"),
        ]
        for value, quote_text in cases:
            verified, rejected = rwc.verify_fact_sheet({
                "size_m2": {"value": value, "basis": "total",
                            "quotes": [_quote(quote_text)]},
            }, sources)
            self.assertEqual(rejected, [], (value, quote_text, rejected))
            self.assertEqual(verified["size_m2"]["value"], value)

    def test_model_calls_request_extended_timeout(self):
        mock = _ChatMock()
        result = self._run(mock)
        self.assertEqual(result["status"], "ok", result["errors"])
        self.assertGreaterEqual(rwc.MODEL_TIMEOUT_S, 600.0)
        self.assertEqual(mock.timeouts,
                         [rwc.MODEL_TIMEOUT_S] * result["model_calls"]["count"])

    def test_module_budget_uses_32000_tokens_and_600s_regardless_of_global_ceiling(self):
        mock = _ChatMock()
        seen_payloads = []
        original = mock.__call__

        def capture(*, messages, payload=None, timeout=240.0, **kwargs):
            seen_payloads.append((dict(payload or {}), timeout))
            return original(messages=messages, payload=payload, timeout=timeout, **kwargs)

        with patch.object(rwc.llm_chain, "chat", side_effect=capture), \
                patch.object(rwc.llm_chain, "output_ceiling", return_value=1000):
            result = rwc.run("via-55", _inputs=make_inputs())
        self.assertEqual(result["status"], "ok", result["errors"])
        self.assertGreaterEqual(len(seen_payloads), 3)
        for payload, timeout in seen_payloads:
            self.assertEqual(payload["max_tokens"], 32000)
            self.assertEqual(timeout, 600.0)

    def test_confidence_high_medium_and_low_rules(self):
        verified = {
            "size_m2": {"value": [40, 80], "quotes": []},
            "bedrooms": {"value": [1, 2], "quotes": []},
            "delivery": {"value": {"year": 2027}, "quotes": []},
            "unit_types": {"value": ["1 Bedroom"], "quotes": []},
            "bathrooms": {"value": [1, 1], "quotes": []},
            "amenities": {"value": ["pool"], "quotes": []},
            "availability": {"value": {
                "as_of": "2026-11-15", "offered_unit_types": ["1 Bedroom"],
                "listed_price_min": 100000, "listed_price_max": 200000,
                "currency": "USD", "source_document_id": SOURCE_ID,
                "status_basis": "stated",
            }},
        }
        fresh = [{"modified_time": "2026-06-01T00:00:00Z"}]
        now = datetime(2026, 12, 18, tzinfo=timezone.utc)
        statuses, high = rwc.compute_confidence(
            verified, [], price_display="USD 100,000", sources=fresh, now=now)
        self.assertEqual(high["level"], "high")
        self.assertEqual(high["reasons"], [])
        self.assertEqual(high["sources_newest"], "2026-06-01")
        self.assertEqual(high["availability_confidence"], "high")
        self.assertEqual(high["availability"]["status_basis"], "stated")
        self.assertEqual(statuses["size_m2"], "verified")

        # Doubtful core fact -> low; doubtful non-core -> medium.
        _, low = rwc.compute_confidence(
            verified,
            [{"kind": "fact_suspicion", "field": "bathrooms", "problem": "unclear"}],
            price_display="USD 100,000", sources=fresh, now=now)
        self.assertEqual(low["level"], "low")
        self.assertIn("bathrooms", " ".join(low["reasons"]))
        _, medium = rwc.compute_confidence(
            verified,
            [{"kind": "fact_suspicion", "field": "amenities", "problem": "unclear"}],
            price_display="USD 100,000", sources=fresh, now=now)
        self.assertEqual(medium["level"], "medium")

        # Removed sentences in two blocks, or missing price -> low.
        _, low = rwc.compute_confidence(
            verified, [], price_display="USD 100,000", sources=fresh, now=now,
            removals=[{"block": "description_html", "sentence": "a"},
                      {"block": "es.description_html", "sentence": "b"}])
        self.assertEqual(low["level"], "low")
        self.assertIn("removed", " ".join(low["reasons"]))
        _, low = rwc.compute_confidence(
            verified, [], price_display="", sources=fresh, now=now)
        self.assertEqual(low["level"], "low")
        self.assertIn("price display missing", low["reasons"])

        # Thin core coverage -> medium; stale newest source -> medium with reason.
        thin = {key: (value if key == "size_m2" else None)
                for key, value in verified.items()}
        _, medium = rwc.compute_confidence(
            thin, [], price_display="USD 100,000", sources=fresh, now=now)
        self.assertEqual(medium["level"], "medium")
        self.assertIn("fewer than 2", " ".join(medium["reasons"]))
        old_sources = [{"modified_time": "2024-01-01T00:00:00Z"}]
        _, medium = rwc.compute_confidence(
            verified, [], price_display="USD 100,000", sources=old_sources, now=now)
        self.assertEqual(medium["level"], "medium")
        self.assertIn("sources may be outdated", medium["reasons"])
        self.assertEqual(medium["sources_newest"], "2024-01-01")

    def test_run_result_carries_confidence_and_sources_newest(self):
        inputs = make_inputs()
        inputs["sources"][0]["modified_time"] = "2026-06-01T00:00:00Z"
        mock = _ChatMock()
        result = self._run(mock, inputs=inputs)
        self.assertEqual(result["status"], "ok", result["errors"])
        self.assertEqual(result["sources_newest"], "2026-06-01")
        self.assertEqual(result["confidence"]["sources_newest"], "2026-06-01")
        self.assertEqual(result["confidence"]["level"], "high")
        self.assertEqual(result["fact_status"]["size_m2"], "verified")
        self.assertEqual(result["fact_status"]["amenities"], "verified")

    def test_fact_suspicion_naming_a_core_field_marks_it_doubtful(self):
        suspicion = {"findings": [{
            "kind": "fact_suspicion", "field": "size_m2",
            "problem": "the area may not be the built area",
        }]}
        mock = _ChatMock(check=suspicion)
        result = self._run(mock)
        self.assertEqual(result["status"], "ok", result["errors"])
        self.assertEqual(result["fact_status"]["size_m2"], "doubtful")
        self.assertEqual(result["confidence"]["level"], "low")
        self.assertIn("size_m2", " ".join(result["confidence"]["reasons"]))
        self.assertEqual(result["audit"][0]["field"], "size_m2")

    def _availability_source(self, text, doc_type="price_list"):
        return [{
            "document_id": SOURCE_ID,
            "drive_file_id": SOURCE_ID,
            "name": "price.pdf",
            "text": text,
            "doc_type": doc_type,
            "type": doc_type,
        }]

    def _stated_availability_text(self):
        return (
            "LISTA DE PRECIOS TORRE A - FECHA 15 DE NOVIEMBRE DE 2026\n"
            "A-101 2 RECAMARAS VENDIDO $2,500,000 MXN\n"
            "A-102 2 RECAMARAS DISPONIBLE $2,550,000 MXN\n"
            "A-103 2 RECAMARAS DISPONIBLE $2,600,000 MXN\n"
            "A-104 3 RECAMARAS VENDIDO $4,700,000 MXN\n"
            "A-105 3 RECAMARAS DISPONIBLE $4,800,000 MXN\n"
            "Notas: precios sujetos a cambio sin previo aviso. Contacta a tu "
            "asesor comercial para conocer los esquemas de pago autorizados y "
            "las condiciones de entrega vigentes del desarrollo. Los importes "
            "incluyen acabados estándar y no incluyen gastos de escrituración "
            "ni mobiliario. La información de esta lista es informativa y " 
            "puede actualizarse en cualquier momento por parte del promotor.\n"
        )

    def test_read_prompt_requires_residential_newest_list_and_reader_basis(self):
        prompt = rwc._read_prompt("Example", [{
            "document_id": SOURCE_ID, "drive_name": "price.pdf",
            "doc_type": "price_list", "prompt_text": "source text",
        }])
        self.assertIn("most recent dated price list or availability document",
                      prompt)
        self.assertIn("RESIDENTIAL units only", prompt)
        self.assertIn("exclude commercial locales, parking spaces, "
                      "storage/bodegas", prompt)
        self.assertIn("lots or land", prompt)
        self.assertIn('"status_basis": "stated" | "colour_only" | "not_stated"',
                      prompt)
        self.assertIn("status_quotes", prompt)
        self.assertIn("downgraded to \"not_stated\"", prompt)

    def test_availability_as_of_year_must_be_quoted_and_values_verify(self):
        text = self._stated_availability_text()
        sources = self._availability_source(text)
        raw = {"availability": {
            "as_of": {"value": "15 de noviembre de 2026",
                      "quotes": [_quote("15 de noviembre de 2026")]},
            "offered_unit_types": {"value": [
                {"value": "2 Recamaras", "quotes": [_quote("2 RECAMARAS")]},
                {"value": "3 Recamaras", "quotes": [_quote("3 RECAMARAS")]},
            ]},
            "listed_price_min": {"value": 2500000,
                                 "quotes": [_quote("$2,500,000")]},
            "listed_price_max": {"value": 4800000,
                                 "quotes": [_quote("$4,800,000")]},
            "currency": "MXN",
            "source_document_id": SOURCE_ID,
            "status_basis": "stated",
            "basis_note": "status words beside each unit",
            "status_quotes": [_quote("A-102 2 RECAMARAS DISPONIBLE")],
        }}
        verified, rejected = rwc.verify_fact_sheet(raw, sources)
        self.assertEqual(rejected, [])
        availability = verified["availability"]
        value = availability["value"]
        self.assertEqual(value["as_of"], "2026-11-15")
        self.assertEqual(value["offered_unit_types"],
                         ["2 Recamaras", "3 Recamaras"])
        self.assertEqual(value["listed_price_min"], 2500000)
        self.assertEqual(value["listed_price_max"], 4800000)
        self.assertEqual(value["currency"], "MXN")
        self.assertEqual(value["status_basis"], "stated")
        self.assertEqual(value["basis_note"], "status words beside each unit")
        self.assertNotIn("status_basis_counts", value)
        self.assertEqual(availability["source_document_id"], SOURCE_ID)
        self.assertEqual(availability["field_quotes"]["status_basis"][0]["quote"],
                         "A-102 2 RECAMARAS DISPONIBLE")

        bad_year = {"availability": {
            "as_of": {"value": "15 de noviembre de 2025",
                      "quotes": [_quote("15 de noviembre de 2026")]},
            "status_basis": "not_stated",
            "source_document_id": SOURCE_ID,
        }}
        verified, rejected = rwc.verify_fact_sheet(bad_year, sources)
        self.assertIsNone(verified["availability"])
        self.assertTrue(any("year 2025 not in any valid quote" in item["reason"]
                            for item in rejected), rejected)

        bad_price = {"availability": {
            "as_of": {"value": "15 de noviembre de 2026",
                      "quotes": [_quote("15 de noviembre de 2026")]},
            "listed_price_min": {"value": 9999999,
                                 "quotes": [_quote("$2,500,000")]},
            "status_basis": "not_stated",
            "source_document_id": SOURCE_ID,
        }}
        verified, rejected = rwc.verify_fact_sheet(bad_price, sources)
        self.assertIsNone(verified["availability"])
        self.assertTrue(any("9999999" in item["reason"] for item in rejected),
                        rejected)

    def test_reader_status_basis_is_taken_as_given(self):
        text = self._stated_availability_text()
        sources = self._availability_source(text)
        raw = {"availability": {
            "as_of": {"value": "15 de noviembre de 2026",
                      "quotes": [_quote("15 de noviembre de 2026")]},
            "listed_price_min": {"value": 2500000,
                                 "quotes": [_quote("$2,500,000")]},
            "listed_price_max": {"value": 4800000,
                                 "quotes": [_quote("$4,800,000")]},
            "currency": "MXN", "source_document_id": SOURCE_ID,
            "status_basis": "colour_only",
            "basis_note": "colour-filled cells only",
        }}
        verified, rejected = rwc.verify_fact_sheet(raw, sources)
        self.assertEqual(rejected, [])
        # The READER decides; code does not override it from text keywords.
        self.assertEqual(verified["availability"]["value"]["status_basis"],
                         "colour_only")
        self.assertEqual(verified["availability"]["value"]["basis_note"],
                         "colour-filled cells only")

    def test_stated_basis_without_verifiable_quote_downgrades(self):
        text = self._stated_availability_text()
        sources = self._availability_source(text)
        base = {
            "as_of": {"value": "15 de noviembre de 2026",
                      "quotes": [_quote("15 de noviembre de 2026")]},
            "listed_price_min": {"value": 2500000,
                                 "quotes": [_quote("$2,500,000")]},
            "listed_price_max": {"value": 4800000,
                                 "quotes": [_quote("$4,800,000")]},
            "currency": "MXN", "source_document_id": SOURCE_ID,
            "status_basis": "stated",
            "basis_note": "claims per-unit status",
        }
        verified, rejected = rwc.verify_fact_sheet(
            {"availability": base}, sources)
        self.assertEqual(verified["availability"]["value"]["status_basis"],
                         "not_stated")
        self.assertTrue(any(item.get("field") == "availability.status_basis"
                            and "verifiable per-unit status quote"
                            in item.get("reason", "")
                            for item in rejected), rejected)

        unverifiable = dict(base)
        unverifiable["status_quotes"] = [_quote("VENDIDO A-999")]
        verified, rejected = rwc.verify_fact_sheet(
            {"availability": unverifiable}, sources)
        self.assertEqual(verified["availability"]["value"]["status_basis"],
                         "not_stated")
        self.assertTrue(any("quote not found" in item.get("reason", "")
                            for item in rejected), rejected)

    def test_writer_prompt_only_allows_availability_when_stated(self):
        identity = make_inputs()["identity"]
        for basis in ("stated", "colour_only", "not_stated"):
            facts = {"availability": {"value": {
                "as_of": "2026-11-15", "offered_unit_types": ["2 Bedroom"],
                "listed_price_min": 2500000, "listed_price_max": 4800000,
                "currency": "MXN", "source_document_id": SOURCE_ID,
                "status_basis": basis,
                "basis_note": "reader note",
            }}}
            prompt = rwc._write_prompt(identity, "MXN 2,500,000", facts,
                                       ["en", "es"])
            self.assertIn('"status_basis": "' + basis + '"', prompt)
            self.assertIn("ONLY when its", " ".join(prompt.split()))
            self.assertIn("never imply that units are available",
                          " ".join(prompt.split()))
            self.assertIn("list prices as of 2026-11-15", prompt)
            self.assertNotIn("basis_note", prompt)
            view = rwc._unverified_rejected_defaults(facts)
            self.assertEqual(view["availability"]["status_basis"], basis)
            self.assertNotIn("status_basis_counts", view["availability"])

    def test_availability_confidence_reasons_and_90_day_staleness(self):
        base = {
            "size_m2": {"value": [40, 80], "quotes": []},
            "bedrooms": {"value": [1, 2], "quotes": []},
            "delivery": {"value": {"year": 2027}, "quotes": []},
            "unit_types": {"value": ["1 Bedroom"], "quotes": []},
            "bathrooms": {"value": [1, 1], "quotes": []},
            "amenities": {"value": ["pool"], "quotes": []},
        }
        now = datetime(2026, 12, 18, tzinfo=timezone.utc)
        fresh_sources = [{"modified_time": "2026-06-01T00:00:00Z"}]

        def conf(as_of, basis, price_source=None):
            facts = dict(base)
            facts["availability"] = {"value": {
                "as_of": as_of, "status_basis": basis,
                "offered_unit_types": [], "listed_price_min": None,
                "listed_price_max": None, "currency": None,
                "source_document_id": SOURCE_ID,
            }}
            return rwc.compute_confidence(
                facts, [], price_display="USD 100,000",
                sources=fresh_sources, price_source=price_source,
                now=now)[1]

        fresh_stated = conf("2026-11-15", "stated")
        self.assertEqual(fresh_stated["level"], "high")
        self.assertEqual(fresh_stated["availability_confidence"], "high")
        self.assertEqual(fresh_stated["reasons"], [])

        colour = conf("2026-11-15", "colour_only")
        self.assertEqual(colour["level"], "high")
        self.assertEqual(colour["availability_confidence"], "low")
        self.assertIn("availability shown by colour only; not stated",
                      colour["reasons"])

        not_stated = conf("2026-11-15", "not_stated")
        self.assertEqual(not_stated["level"], "high")
        self.assertEqual(not_stated["availability_confidence"], "low")
        self.assertIn("availability not stated", not_stated["reasons"])

        no_price = conf("2026-11-15", "stated", price_source="none")
        self.assertEqual(no_price["level"], "high")
        self.assertIn("no current price list", no_price["reasons"])

        stale = conf("2026-08-01", "stated")
        self.assertEqual(stale["level"], "medium")
        self.assertIn("price list older than 90 days", stale["reasons"])
        self.assertEqual(stale["availability_confidence"], "high")

        stale_colour = conf("2026-08-01", "colour_only")
        self.assertEqual(stale_colour["level"], "medium")
        self.assertIn("availability shown by colour only; not stated",
                      stale_colour["reasons"])
        self.assertIn("price list older than 90 days", stale_colour["reasons"])

    def _availability_fact(self, sources_text, *, status_basis="stated",
                           as_of_quote="14 de diciembre de 2026",
                           as_of="2026-12-14",
                           min_value=10649509, max_value=24190387,
                           min_quote="10,649,509", max_quote="24,190,387"):
        fact = base_fact_sheet()
        fact["availability"] = {
            "as_of": {"value": as_of_quote,
                      "quotes": [_quote(as_of_quote)]},
            "offered_unit_types": {"value": [
                {"value": "2 Bedroom", "quotes": [_quote("2 Bedroom")]},
            ]},
            "listed_price_min": {"value": min_value,
                                 "quotes": [_quote(min_quote)]},
            "listed_price_max": {"value": max_value,
                                 "quotes": [_quote(max_quote)]},
            "currency": "MXN",
            "source_document_id": SOURCE_ID,
            "status_basis": status_basis,
            "basis_note": "reader decided",
        }
        if status_basis == "stated":
            fact["availability"]["status_quotes"] = [
                _quote("A-102 2 Bedroom DISPONIBLE")
            ]
        return fact

    def _woha_inputs(self):
        list_text = (
            "\nLISTA DE PRECIOS 14 DE DICIEMBRE DE 2026\n"
            "A-101 2 Bedroom VENDIDO 10,649,509 MXN\n"
            "A-102 2 Bedroom DISPONIBLE 24,190,387 MXN\n"
        )
        inputs = make_inputs()
        inputs["sources"][0]["text"] = SOURCE_TEXT + list_text
        inputs["sources"][0]["prompt_text"] = SOURCE_TEXT + list_text
        inputs["sources"][0]["normalized_text"] = rwc._norm_fold(
            SOURCE_TEXT + list_text)
        inputs["sources"][0]["modified_time"] = "2026-12-14T00:00:00Z"
        inputs["price_display"] = "$90,500 - $200,000 USD"
        return inputs

    def test_newer_price_list_overrides_catalog_price_and_display(self):
        facts = self._availability_fact(None)
        mock = _ChatMock(fact_sheet=facts)
        with patch.object(rwc.wix_content, "usd_price_display",
                          side_effect=lambda structured: (
                              f"${structured['price_range']} USD converted"
                          )):
            result = self._run(mock, inputs=self._woha_inputs())
        self.assertEqual(result["status"], "ok", result["errors"])
        self.assertEqual(result["price_source"], "price_list")
        self.assertEqual(result["price_source_document_id"], SOURCE_ID)
        self.assertEqual(result["price_source_as_of"], "2026-12-14")
        self.assertEqual(result["listing_currency"], "MXN")
        self.assertEqual(result["listing_price_min"], 10649509)
        self.assertEqual(result["listing_price_max"], 24190387)
        self.assertEqual(result["listing_price"]["price_range"],
                         "10,649,509 - 24,190,387 MXN")
        self.assertIn("converted", result["price_display"])
        self.assertNotEqual(result["price_display"], "$90,500 - $200,000 USD")
        writer_prompts = [prompt for prompt, tag in zip(mock.prompts,
                                                        mock.purposes)
                          if tag.startswith("WRITE")]
        self.assertIn(result["price_display"], writer_prompts[0])
        self.assertNotIn("$90,500 - $200,000 USD", writer_prompts[0])
        self.assertEqual(result["confidence"]["availability_confidence"],
                         "high")
        self.assertEqual(result["confidence"]["reasons"], [])
        self.assertIsNone(result["notice"])
        self.assertIsNone(result["noticeEs"])
        self.assertEqual(result["bundle"]["price_display"], result["price_display"])
        self.assertEqual(result["bundle"]["es"]["price_display"],
                         result["price_display"])

    def test_no_verified_list_publishes_price_on_request_without_catalog_fallback(self):
        mock = _ChatMock()  # base_fact_sheet has no availability
        result = self._run(mock)
        self.assertEqual(result["status"], "ok", result["errors"])
        self.assertEqual(result["price_source"], "none")
        self.assertIsNone(result["price_source_document_id"])
        self.assertIsNone(result["price_source_as_of"])
        self.assertIsNone(result["listing_price"])
        self.assertIsNone(result["listing_price_min"])
        self.assertIsNone(result["listing_price_max"])
        self.assertEqual(result["price_display"], "Price on request")
        self.assertEqual(result["bundle"]["price_display"], "Price on request")
        self.assertEqual(result["bundle"]["es"]["price_display"],
                         "Precio a consultar")
        self.assertIsNone(result["notice"])
        self.assertIsNone(result["noticeEs"])
        self.assertIn("no current price list", result["confidence"]["reasons"])
        self.assertEqual(result["confidence"]["availability_confidence"], "low")
        writer_prompt = next(
            prompt for prompt, tag in zip(mock.prompts, mock.purposes)
            if tag.startswith("WRITE"))
        self.assertIn("PRICE_DISPLAY: Price on request", writer_prompt)
        self.assertIn("PRICE_DISPLAY_ES: Precio a consultar", writer_prompt)
        self.assertNotIn("$90,500 - $200,000 USD", writer_prompt)

        from mcp_server import operations_service

        applied = operations_service._apply_verified_facts_to_payload(
            {"development": {"price_range": "$90,500 - $200,000 USD"},
             "structured": {"currency": "USD",
                            "price_range": "$90,500 - $200,000 USD",
                            "price": {"shape": "range"},
                            "price_usd_range_display": "$90,500 - $200,000 USD"}},
            result["verified_facts"],
        )
        structured = applied["structured"]
        self.assertEqual(structured["price_source"], "none")
        self.assertIsNone(structured["price"])
        self.assertIsNone(structured["price_range"])
        self.assertIsNone(structured["price_usd_range_display"])
        self.assertIsNone(structured["price_source_document_id"])
        self.assertIsNone(structured["price_as_of"])
        self.assertIsNone(applied["development"]["price_range"])

    def test_stale_price_list_keeps_amount_with_dated_notice_en_es(self):
        fact = self._availability_fact(None, as_of_quote="1 de agosto de 2026",
                                       as_of="2026-08-01",
                                       min_quote="10,649,509",
                                       max_quote="24,190,387")
        text = (
            "\nLISTA DE PRECIOS 1 DE AGOSTO DE 2026\n"
            "A-101 2 Bedroom VENDIDO 10,649,509 MXN\n"
            "A-102 2 Bedroom DISPONIBLE 24,190,387 MXN\n"
        )
        inputs = make_inputs()
        inputs["sources"][0]["text"] = SOURCE_TEXT + text
        inputs["sources"][0]["prompt_text"] = SOURCE_TEXT + text
        inputs["sources"][0]["normalized_text"] = rwc._norm_fold(SOURCE_TEXT + text)
        mock = _ChatMock(fact_sheet=fact)
        result = self._run(mock, inputs=inputs)
        self.assertEqual(result["status"], "ok", result["errors"])
        self.assertEqual(result["price_source"], "price_list")
        self.assertEqual(result["listing_price_min"], 10649509)
        self.assertEqual(result["notice"],
                         "Prices as of 2026-08-01; may have changed")
        self.assertEqual(result["noticeEs"],
                         "Precios a 2026-08-01; pueden haber cambiado")
        self.assertEqual(result["bundle"]["notice"], result["notice"])
        self.assertEqual(result["bundle"]["noticeEs"], result["noticeEs"])
        self.assertEqual(result["confidence"]["level"], "medium")
        self.assertIn("price list older than 90 days",
                      result["confidence"]["reasons"])

        from mcp_server import operations_service

        frozen = operations_service._freeze_read_write_check_result(
            result, "stale-fingerprint")
        self.assertEqual(frozen["notice"], result["notice"])
        self.assertEqual(frozen["noticeEs"], result["noticeEs"])
        self.assertEqual(frozen["price_source"], "price_list")

    def test_published_payload_price_and_history_use_verified_snapshot_price(self):
        from mcp_server import operations_service, price_history, wix_service

        payload = {
            "development": {
                "name": "Woha", "location": "Tulum", "zone": "Region 15",
                "property_type": "Condo", "status": "Presale",
                "listing_type": "Presale",
                "price_range": "5,910,000 - 10,500,000 MXN",
            },
            "structured": {
                "subject_kind": "development",
                "currency": "MXN", "currency_source": "model",
                "listing_type": "Presale",
                "price_range": "5,910,000 - 10,500,000 MXN",
            },
        }
        verified = {
            "availability": {"value": {
                "as_of": "2026-12-14",
                "offered_unit_types": ["2 Bedroom"],
                "listed_price_min": 10649509,
                "listed_price_max": 24190387,
                "currency": "MXN",
                "source_document_id": SOURCE_ID,
                "status_basis": "stated",
                "basis_note": "per-unit status",
            }},
        }
        applied = operations_service._apply_verified_facts_to_payload(
            payload, verified)
        structured = applied["structured"]
        self.assertEqual(structured["price_source"], "price_list")
        self.assertEqual(structured["price_source_document_id"], SOURCE_ID)
        self.assertEqual(structured["price_as_of"], "2026-12-14")
        self.assertEqual(structured["currency"], "MXN")
        self.assertEqual(structured["price_range"],
                         "10,649,509 - 24,190,387 MXN")
        self.assertEqual(applied["development"]["price_range"],
                         "10,649,509 - 24,190,387 MXN")
        self.assertEqual(structured["price"]["amount_min"], 10649509)
        self.assertEqual(structured["price"]["amount_max"], 24190387)
        self.assertEqual(structured["price"]["currency"], "MXN")
        self.assertEqual(structured["price"]["shape"], "range")
        snapshot = price_history.snapshot(
            {"slug": "woha", "price_range": "5,910,000 - 10,500,000 MXN"},
            applied,
        )
        self.assertEqual(snapshot["price_range"],
                         "10,649,509 - 24,190,387 MXN")
        self.assertEqual(snapshot["currency"], "MXN")
        self.assertEqual(snapshot["price_min"], 10649509)
        self.assertEqual(snapshot["price_max"], 24190387)

        dev = {
            "slug": "woha", "name": "Woha", "location": "Tulum",
            "status": "Presale", "property_type": "Condo",
        }
        price_fact = wix_service.facts.structured_price(
            applied["structured"], subject_kind="development")
        with patch.object(wix_service.currency_module, "convert",
                          side_effect=lambda amount, frm, to: (
                              amount / 20 if (frm, to) == ("MXN", "USD")
                              else amount)):
            delivered = wix_service._delivered_price(price_fact)
        # Wix pins USD; the MXN list price is converted with the FX helper.
        self.assertEqual(delivered["currency"], "USD")
        self.assertEqual(delivered["amount_min"], round(10649509 / 20))
        self.assertEqual(delivered["amount_max"], round(24190387 / 20))
        self.assertIn("USD", delivered["note_en"])

    def test_apply_facts_clears_price_when_no_verified_list(self):
        from mcp_server import operations_service

        payload = {
            "development": {"price_range": "MXN 3,150,000"},
            "structured": {"currency": "MXN",
                           "price_range": "MXN 3,150,000",
                           "price": {"shape": "exact", "amount_min": 3150000},
                           "price_usd_range_display": "$180,000 USD",
                           "price_as_of": "2026-01-01",
                           "price_source_document_id": "old-doc"},
        }
        applied = operations_service._apply_verified_facts_to_payload(
            payload, {"availability": None})
        structured = applied["structured"]
        self.assertEqual(structured["price_source"], "none")
        self.assertIsNone(structured["price"])
        self.assertIsNone(structured["price_range"])
        self.assertIsNone(structured["price_usd_range_display"])
        self.assertIsNone(structured["price_as_of"])
        self.assertIsNone(structured["price_source_document_id"])
        self.assertIsNone(structured["currency_source"])
        self.assertIsNone(applied["development"]["price_range"])

    def test_dry_run_prints_last_provider_error_and_overwrites_result(self):
        script_path = (Path(__file__).resolve().parent.parent
                       / "scripts" / "dry_run_read_write_check.py")
        spec = importlib.util.spec_from_file_location(
            "dry_run_read_write_check_test", script_path)
        script = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(script)
        message = (
            "read model unavailable: every provider in the chain refused:\n"
            "  commandcode: 429 insufficient_quota\n"
            "  opencode: ReadTimeout: read timeout=240.0"
        )
        result = {
            "slug": "slow-slug", "status": "failed", "identity": None,
            "price_display": None, "sources": None, "source_truncation": None,
            "verified_facts": None, "rejected": [], "bundle": None,
            "spec_rows": None, "findings": [], "removed_sentences": [],
            "removals": [], "audit": [], "errors": [message],
            "model_calls": {"count": 1, "provider": None, "providers": [],
                            "durations": [], "calls": []},
        }
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            target = out_dir / "slow-slug.json"
            target.write_text(json.dumps({"status": "old"}), encoding="utf-8")
            stdout = io.StringIO()
            with patch.object(script.rwc, "run", return_value=result), \
                    patch.object(script, "load_current",
                                 return_value={"available": False,
                                               "note": "none"}), \
                    redirect_stdout(stdout):
                status = script.main(["--slugs", "slow-slug",
                                      "--out", str(out_dir)])
            self.assertEqual(status, 0)
            saved = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(saved["status"], "failed")
            self.assertEqual(saved["errors"], [message])
            output = stdout.getvalue()
            self.assertIn("last_error=opencode: ReadTimeout: read timeout=240.0",
                          output)


if __name__ == "__main__":
    unittest.main()
