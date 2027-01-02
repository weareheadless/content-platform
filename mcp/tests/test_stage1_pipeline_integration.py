"""Isolated end-to-end Stage 1 regression through the normal document reader."""

import json
from pathlib import Path
import tempfile
from unittest import mock

from mcp_server import db, llm_chain, operations_service, price_sqm, sync
from test_sync import _WithTempDb


class Stage1PipelineIntegrationTest(_WithTempDb):
    def test_sale_sources_flow_through_preflight_materialization_and_replay(self):
        slug = "stage1-sale"
        self._insert_dev(slug)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            narrative = root / "narrative.txt"
            narrative.write_text(
                "A two-bedroom residence with a shared pool and landscaped gardens.",
                encoding="utf-8",
            )
            price_text = root / "prices.txt"
            source_quote = "Unit A, 50 m2, MXN $2,400,000 with 20% down, 80% at delivery."
            price_text.write_text(source_quote, encoding="utf-8")
            price_pdf = root / "prices.pdf"
            price_pdf.write_bytes(b"isolated fake sale source")
            self._insert_doc(slug, "sale-brochure", "brochure",
                             text_path=str(narrative), mime_type="text/plain")
            db.upsert_document({
                "dev_slug": slug, "drive_file_id": "sale-prices",
                "drive_name": "Current prices.pdf", "doc_type": "price_list",
                "mime_type": "application/pdf", "local_path": str(price_pdf),
                "text_path": str(price_text), "md5": "sale-prices-md5",
                "modified_time": "2026-11-01T00:00:00Z",
            })
            narrative_answer = {
                "description": "A two-bedroom residence with pool and landscaped gardens.",
                "amenities": ["Pool"],
                "property_details": [{"kind": "shared", "en": "Shared pool", "es": "Alberca común",
                                      "source_quote": "shared pool"}],
            }
            price_answer = {
                "currency": "MXN", "currency_quote": "MXN",
                "units": [{
                    "unit": "A", "type": "2_bed", "area_m2": 50, "price": None,
                    "currency": "MXN",
                    "price_options": [{
                        "kind": "financing", "amount": 2_400_000,
                        "quote": "$2,400,000",
                        "condition_quote": "20% down, 80% at delivery.",
                    }],
                }],
            }
            answers = {"document_facts": narrative_answer, "price_list": price_answer}

            def fake_chat(*, purpose, **_):
                return {"choices": [{"message": {"content": json.dumps(answers[purpose])},
                                     "finish_reason": "stop"}]}, mock.Mock(model="fixture-reader")

            with mock.patch.object(llm_chain, "chat", side_effect=fake_chat) as reader:
                for fid in ("sale-brochure", "sale-prices"):
                    doc = db.get_document_by_drive_id(slug, fid)
                    attempted, answer = sync.read_new_document(db.get_development(slug), doc)
                    self.assertTrue(attempted)
                    self.assertIsNotNone(answer)

                generated = operations_service.generate_mcp_draft(slug)
                materialized = operations_service.get_mcp_draft(slug)
                preflight = operations_service.listing_publication_preflight(
                    slug, materialize=True)

                self.assertEqual(
                    generated["generated_payload"]["structured"]["description"],
                    narrative_answer["description"],
                )
                terms = generated["generated_payload"]["structured"]["price"]["terms"]
                self.assertEqual(terms[0]["price_options"][0]["condition_quote"],
                                 "20% down, 80% at delivery.")
                self.assertEqual(
                    materialized["effective_payload"]["structured"]["price"]["terms"],
                    terms,
                )
                for key in ("mcp_generated", "mcp_effective"):
                    self.assertEqual(preflight[key]["structured"]["price"]["terms"], terms)
                    self.assertEqual(preflight[key]["structured"]["description"],
                                     narrative_answer["description"])
                    self.assertEqual(preflight[key]["structured"]["property_details"][0]["es"],
                                     "Alberca común")

                # Identical bytes and the same bytes under alternate Drive IDs
                # must not authorize another paid read.
                for fid in ("sale-brochure", "sale-prices"):
                    attempted, _ = sync.read_new_document(
                        db.get_development(slug),
                        db.get_document_by_drive_id(slug, fid),
                    )
                    self.assertFalse(attempted)
                for fid, role, digest, path, mime in (
                    ("brochure-alias", "brochure", "abc", str(narrative), "text/plain"),
                    ("prices-alias", "price_list", "sale-prices-md5",
                     str(price_pdf), "application/pdf"),
                ):
                    db.upsert_document({
                        "dev_slug": slug, "drive_file_id": fid, "drive_name": fid,
                        "doc_type": role, "mime_type": mime, "local_path": path,
                        "text_path": str(price_text) if role == "price_list" else str(narrative),
                        "md5": digest,
                    })
                    attempted, _ = sync.read_new_document(
                        db.get_development(slug), db.get_document_by_drive_id(slug, fid))
                    self.assertFalse(attempted)

                # A review of the unchanged original may reject an old
                # reading. Withhold its amounts, but retain both the receipt
                # and stored answer so neither alias can buy a replacement.
                stored = db.get_price_sqm(slug, "sale-prices")
                price_sqm.suppress_price_reading(
                    slug, "sale-prices", "sale-prices-md5",
                    reason="Original price is struck through", actor="source-check",
                )
                self.assertEqual(db.get_price_sqm(slug, "sale-prices"), stored)
                for fid in ("sale-prices", "prices-alias"):
                    attempted, _ = sync.read_new_document(
                        db.get_development(slug), db.get_document_by_drive_id(slug, fid))
                    self.assertFalse(attempted)
                held = operations_service.listing_publication_preflight(slug)
                saved_hold = operations_service.listing_publication_preflight(slug, materialize=True)
                self.assertEqual(held["blockers"], saved_hold["blockers"])
                self.assertIn("price_on_request",
                              {item["code"] for item in held["mcp_validation"]["warnings"]})
                for key in ("mcp_generated", "mcp_effective"):
                    self.assertEqual(held[key]["structured"], saved_hold[key]["structured"])
                    price = held[key]["structured"]["price"]
                    self.assertIsNone(price.get("min"))
                    self.assertFalse(price.get("terms"))

            self.assertEqual([call.kwargs["purpose"] for call in reader.call_args_list],
                             ["document_facts", "price_list"])
            self.assertEqual(
                self._conn.execute("SELECT count(*) FROM document_read_requests").fetchone()[0],
                2,
            )
