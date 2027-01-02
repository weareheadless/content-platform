# -*- coding: utf-8 -*-
"""S6 (§3a): append-only extraction evidence and no-loss candidates.

`extracted` is one mutable row per document (`ON CONFLICT ... DO UPDATE`), so a
later, weaker extraction overwrote the evidence an approved revision used. These
tests pin the fix:

- every extraction also appends to `extraction_versions`, idempotently per
  (document, hash, extractor version), and history survives deletion;
- a document whose recorded hash no longer matches its current md5 is a stale
  extraction: it is not composed and is recorded as an `evidence_gaps` entry;
- a candidate keeps the approved revision's value for a fact-owned field the
  fresh composition withheld, marks it `pending_review`, and never resurrects an
  approved omission;
- draft generation and automatic updates use the candidate builder; the consumer
  read path does not.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import (catalog, config, db, extract_info, facts, operations_service,
                        price_sqm)


class _Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        patch = mock.patch.object(config, "CATALOG_DB", Path(self.dir.name) / "t.db")
        patch.start()
        self.addCleanup(patch.stop)
        patch_data = mock.patch.object(config, "DATA_DIR", Path(self.dir.name))
        patch_data.start()
        self.addCleanup(patch_data.stop)
        db._local.conn = None
        self.addCleanup(setattr, db._local, "conn", None)
        db.init_db()
        self.slug = "candidate-test"
        db.insert_development(
            {"slug": self.slug, "name": "Candidate Test",
             "location": "Tulum", "zone": "Region 15"},
            lifecycle_state="active", canonical_source="test",
        )
        db.update_development_fields(self.slug, {"data_state": "current"})
        self._revision = 0

    # -- fixtures ---------------------------------------------------------

    def _insert_document(self, *, drive_file_id="d1", md5="hash-1",
                         name="pricelist.pdf", doc_type="price_list",
                         text="Two bedroom residences from 3,150,000 MXN.\n",
                         modified_time="2026-11-19T10:00:00Z"):
        text_path = Path(self.dir.name) / f"{drive_file_id}.txt"
        text_path.write_text(text, encoding="utf-8")
        db.upsert_document({
            "dev_slug": self.slug, "drive_file_id": drive_file_id,
            "drive_name": name, "doc_type": doc_type, "md5": md5,
            "modified_time": modified_time,
            "local_path": f"docs/{drive_file_id}.pdf",
            "text_path": str(text_path), "text_chars": len(text),
        })
        return drive_file_id

    def _set_md5(self, drive_file_id, md5):
        db.upsert_document({
            "dev_slug": self.slug, "drive_file_id": drive_file_id,
            "drive_name": "pricelist.pdf", "doc_type": "price_list", "md5": md5,
            "local_path": f"docs/{drive_file_id}.pdf",
            "text_path": str(Path(self.dir.name) / f"{drive_file_id}.txt"),
            "text_chars": 10,
        })

    def _extract(self, data, *, drive_file_id="d1", doc_type="price_list"):
        extract_info.store_extraction(
            self.slug, drive_file_id, doc_type, data, "test-model",
        )

    def _read_dimensions(self, quote, **values):
        self._extract({**values, "dimension_evidence": {
            field: {"quote": quote, "scope": "development"} for field in values
        }})

    def _price_list(self, *, drive_file_id="d1", currency="MXN",
                    as_of="2026-11-19", low=3_150_000, high=None,
                    size_min=90, size_max=120, scope=None, unit="2 Bedroom"):
        """Publish the stored price list the listing's price is read from.

        Plan §3: the price is the newest *current* `price_sqm` row whose
        document still exists, not an `extract_info` string. A test that cares
        about the price therefore states what the folder holds and lets
        `price_sqm.current_prices` decide.
        """
        high = low if high is None else high
        envelope = {
            "as_of": as_of, "as_of_quote": as_of,
            "scope": scope, "scope_quote": scope,
            "currency": currency, "currency_basis": "printed", "input": "text",
            "discounts": [],
            "reader": f"text@{price_sqm.PRICE_READER_VERSION}",
            "types": {"2_bed": {
                "min_price": low, "min_price_unit": unit,
                "min_price_size_m2": size_min,
                "max_price": high, "max_price_unit": unit,
                "max_price_size_m2": size_max,
                "size_min_m2": size_min, "size_max_m2": size_max,
                "units_priced": 1,
            }},
        }
        db.upsert_price_sqm(self.slug, drive_file_id, currency, {},
                            source_md5=db.get_document_by_drive_id(self.slug, drive_file_id)["md5"],
                            type_ranges_json=json.dumps(envelope))

    def _approve(self, payload):
        self._revision += 1
        conn = db.get_conn()
        now = db._now()
        cur = conn.execute(
            """INSERT INTO publication_drafts
               (dev_slug, target, revision, generated_payload_json, overrides_json,
                effective_payload_json, validation_json, content_hash, status,
                created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (self.slug, "mcp", self._revision, "{}", "{}", json.dumps(payload),
             "{}", f"hash-{self._revision}", "published", now, now),
        )
        conn.execute(
            """INSERT INTO publication_revisions
               (dev_slug, target, draft_id, draft_revision, content_hash,
                payload_json, status, created_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (self.slug, "mcp", cur.lastrowid, self._revision,
             f"hash-{self._revision}", json.dumps(payload, sort_keys=True),
             "succeeded", now),
        )
        conn.commit()

    def _fresh_payload(self):
        dev = db.get_development(self.slug)
        return catalog.build_payload(dev, include_published=False)

    def _kept(self, payload):
        basis = payload["structured"]["candidate_basis"]
        return {item["field"]: item["reason"]
                for item in basis["kept_pending_review"]}


class ExtractionVersionHistoryTest(_Base):
    def test_an_older_document_keeps_its_versions_after_deletion(self):
        self._insert_document()
        self._extract({"price_range": "3,150,000 MXN", "currency": "MXN"})
        # Same document hash and extractor version: re-saving does not churn the
        # history, and the original evidence is the row that survives.
        self._extract({"description": "weaker re-extraction"})
        versions = db.get_extraction_versions(self.slug, "d1")
        self.assertEqual(len(versions), 1)
        self.assertEqual(versions[0]["data"]["price_range"], "3,150,000 MXN")

        # A changed document appends a new version.
        self._set_md5("d1", "hash-2")
        self._extract({"price_range": "3,500,000 MXN"})
        self.assertEqual(len(db.get_extraction_versions(self.slug, "d1")), 2)

        db.remove_document(self.slug, "d1")
        surviving = db.get_extraction_versions(self.slug, "d1")
        self.assertEqual(len(surviving), 2)
        self.assertEqual(
            [v["document_hash"] for v in surviving], ["hash-1", "hash-2"])
        self.assertIsNone(extract_info.get_extraction(self.slug, "d1"))

    def test_resaving_the_same_extraction_is_idempotent(self):
        self._insert_document()
        data = {"price_range": "3,150,000 MXN", "currency": "MXN"}
        self._extract(data)
        self._extract(data)
        self._extract(data)
        versions = db.get_extraction_versions(self.slug, "d1")
        self.assertEqual(len(versions), 1)
        self.assertEqual(
            db.latest_extraction_version(self.slug, "d1")["document_hash"], "hash-1")

    def test_a_new_extractor_version_or_content_appends_a_row(self):
        self._insert_document()
        self._extract({"price_range": "3,150,000 MXN"})
        conn = db.get_conn()
        with db.transaction() as conn:
            db.record_extraction_version(
                conn, dev_slug=self.slug, drive_file_id="d1", doc_type="price_list",
                document_hash="hash-1", data={"price_range": "3,150,000 MXN"},
                model="test-model", extractor_version="future", now=db._now(),
            )
        data = {"price_range": "3,150,000 MXN"}
        self._extract(data)  # same hash/version as the first, appended nothing new
        versions = db.get_extraction_versions(self.slug, "d1")
        self.assertEqual(len(versions), 2)
        self.assertEqual(
            {v["extractor_version"] for v in versions}, {extract_info.EXTRACTOR_VERSION, "future"})


class EvidenceGapTest(_Base):
    def test_a_missing_extraction_is_recorded_as_a_gap(self):
        self._insert_document()
        payload = self._fresh_payload()
        gaps = payload["structured"]["evidence_gaps"]
        self.assertIn("no_extraction", {g["gap"] for g in gaps})

    def test_a_document_with_no_readable_text_is_recorded_as_a_gap(self):
        db.upsert_document({
            "dev_slug": self.slug, "drive_file_id": "d1", "drive_name": "empty.pdf",
            "doc_type": "brochure", "md5": "hash-1", "text_path": None,
            "local_path": "docs/empty.pdf", "text_chars": 0,
        })
        payload = self._fresh_payload()
        gaps = payload["structured"]["evidence_gaps"]
        self.assertIn("no_text", {g["gap"] for g in gaps})


class StaleExtractionTest(_Base):
    """A stale extraction is not composed, so the approved value is kept.

    The price is no longer read from an extraction (plan §3: it comes from the
    current price list), so these tests use a fact the extraction still owns —
    the bathroom count a brochure states.
    """

    def test_a_hash_change_makes_the_extraction_stale_and_keeps_approved(self):
        self._insert_document(md5="hash-1", text="2 bathrooms")
        self._read_dimensions("2 bathrooms", bathrooms=2)
        approved = self._fresh_payload()
        self.assertEqual(approved["structured"]["bathrooms"], 2)
        self._approve(approved)

        # The source document changed; the recorded extraction no longer matches.
        self._set_md5("d1", "hash-2")
        candidate = catalog.build_candidate_payload(self.slug)

        gaps = {g["gap"] for g in candidate["structured"]["evidence_gaps"]}
        self.assertIn("stale_extraction", gaps)
        # The stale extraction is not composed, so the approved value is kept.
        self.assertEqual(candidate["structured"]["bathrooms"], 2)
        self.assertIn("bathrooms", self._kept(candidate))

    def test_a_null_hash_cannot_establish_current_facts(self):
        self._insert_document(md5="hash-1")
        self._extract({"bathrooms": 2, "unit_types": "2 Bedroom"})
        with db.transaction() as conn:
            conn.execute(
                "UPDATE extracted SET document_hash=NULL WHERE dev_slug=?",
                (self.slug,),
            )
        payload = self._fresh_payload()
        self.assertIsNone(payload["structured"].get("bathrooms"))
        self.assertIn("stale_extraction",
                         {g["gap"] for g in payload["structured"]["evidence_gaps"]})


class CandidateBuilderTest(_Base):
    def test_replaced_list_or_resale_without_ask_cannot_inherit_project_price(self):
        self._insert_document(md5="original")
        self._price_list()
        approved = self._fresh_payload()
        self.assertTrue(approved["structured"]["price_range"])
        self._approve(approved)
        for status, digest in (("Development", "new"), ("Resale", "original")):
            with self.subTest(status=status):
                self._set_md5("d1", digest)
                db.update_development_fields(self.slug, {"status": status})
                candidate = catalog.build_candidate_payload(self.slug)
                self.assertIsNone(candidate["structured"]["price_range"])
                self.assertIsNone(candidate["development"]["price_range"])
                self.assertIsNone(candidate["typed_facts"]["price"].get("amount_min"))
                self.assertNotIn("price_range", self._kept(candidate))

    def test_pricing_sample_is_not_listing_size_evidence(self):
        self._insert_document()
        self._price_list()
        payload = self._fresh_payload()
        self.assertEqual(payload["structured"]["price_range"], "3,150,000 - 3,150,000 MXN")
        self.assertEqual(price_sqm.current_prices(self.slug)["size_m2_min"], 90)
        for field in ("size_m2_min", "size_m2_max"):
            self.assertIsNone(payload[field])
            self.assertIsNone(payload["structured"][field])

    def test_explicitly_withheld_bound_does_not_revive_the_approved_range(self):
        self._insert_document(text="Interior areas 90 to 120 m²")
        self._price_list()
        self._read_dimensions("Interior areas 90 to 120 m²", size_m2_min=90, size_m2_max=120)
        approved = self._fresh_payload()
        self.assertEqual((approved["size_m2_min"], approved["size_m2_max"]), (90, 120))
        self._approve(approved)

        db.save_fact_reading({
            "dev_slug": self.slug, "field_name": "size_m2_min",
            "action": "withhold", "source_label": "Price sheet",
            "source_id": "d1", "source_hash": "hash-1",
            "source_quote": "The quoted measurement is terrace area.",
            "locator": {"page": 1}, "reading_version": facts.READING_VERSION,
            "review_input_hash": "reviewed-price-sheet", "evidence_as_of": "2026-11-19",
        })

        preflight = operations_service.listing_publication_preflight(self.slug)
        candidate = preflight["mcp_generated"]
        for field in ("size_m2_min", "size_m2_max"):
            self.assertIsNone(candidate[field])
            self.assertIsNone(candidate["structured"][field])
            self.assertNotIn(field, self._kept(candidate))
        self.assertEqual(candidate["typed_facts"]["areas"], [])
        self.assertEqual(candidate["structured"]["price"], approved["structured"]["price"])
        self.assertEqual(db.get_latest_publication_revision(self.slug, "mcp")["payload"],
                         approved)

    def test_no_approved_revision_returns_the_ordinary_fresh_payload(self):
        self._insert_document()
        self._extract({"price_range": "3,150,000 MXN", "currency": "MXN"})
        fresh = self._fresh_payload()
        candidate = catalog.build_candidate_payload(self.slug)
        self.assertNotIn("candidate_basis", candidate["structured"])
        self.assertEqual(candidate["structured"]["price_range"],
                         fresh["structured"]["price_range"])

    def test_a_fewer_field_reextraction_keeps_the_approved_value_pending(self):
        self._insert_document(text="A residential development in Tulum with 2 bathrooms.\n")
        self._read_dimensions("2 bathrooms", bathrooms=2)
        approved = self._fresh_payload()
        self._approve(approved)

        # A later, weaker extraction of the same document loses the fact.
        self._extract({"description": "weaker re-extraction with no bathrooms"})
        candidate = catalog.build_candidate_payload(self.slug)

        self.assertEqual(candidate["structured"]["bathrooms"], 2)
        kept = self._kept(candidate)
        self.assertIn("bathrooms", kept)
        # Kept, but explicitly not presented as current.
        self.assertEqual(
            candidate["structured"]["resolution"]["bathrooms"]["kind"],
            "approved_pending_review",
        )
        self.assertEqual(candidate["structured"]["candidate_basis"]["changed"], [])
        self.assertIn("bathrooms",
                      candidate["structured"]["candidate_basis"]["withheld"])

    def test_a_current_value_replaces_the_approved_value_and_reports_changed(self):
        """A newer price list replaces the approved price.

        Plan §3: the price moves when the current list moves, never because an
        extraction was re-read, so this test republishes the stored sheet.
        """
        self._insert_document(text="A residential development in Tulum.\n")
        self._price_list(low=3_150_000)
        self._approve(self._fresh_payload())
        approved_range = self._fresh_payload()["structured"]["price_range"]
        self.assertIn("3,150,000", approved_range)

        # The next list prices the same units higher.
        self._price_list(low=3_500_000, as_of="2026-12-01")
        candidate = catalog.build_candidate_payload(self.slug)

        self.assertEqual(candidate["structured"]["price_range"],
                         "3,500,000 - 3,500,000 MXN")
        self.assertIn("price_range",
                      candidate["structured"]["candidate_basis"]["changed"])
        self.assertNotIn("price_range", self._kept(candidate))

    def test_a_changed_bound_value_is_replaced_and_reports_changed(self):
        """Fresh evidence for a bound replaces the approved value, not kept."""
        self._insert_document(text="Interior area 50 m²")
        self._read_dimensions("Interior area 50 m²", size_m2_min=50, size_m2_max=50)
        self._approve(self._fresh_payload())

        self._set_md5("d1", "hash-2")
        Path(self.dir.name, "d1.txt").write_text("Interior area 65 m²", encoding="utf-8")
        self._read_dimensions("Interior area 65 m²", size_m2_min=65, size_m2_max=65)
        candidate = catalog.build_candidate_payload(self.slug)

        self.assertEqual(candidate["structured"]["size_m2_min"], 65)
        self.assertEqual(candidate["size_m2_max"], 65)
        self.assertTrue(
            {"size_m2_min", "size_m2_max"}
            & set(candidate["structured"]["candidate_basis"]["changed"]),
        )

    def test_suppressed_list_does_not_revive_approved_amount(self):
        self._insert_document(text="Two bedroom residences.\n")
        self._price_list()
        approved = self._fresh_payload()
        self.assertTrue(approved["structured"]["price_range"])
        self._approve(approved)
        digest = db.get_document_by_drive_id(self.slug, "d1")["md5"]
        price_sqm.suppress_price_reading(
            self.slug, "d1", digest, reason="conflicting amounts", actor="test")
        candidate = catalog.build_candidate_payload(self.slug)
        self.assertTrue(candidate["structured"]["price_list_blocked"])
        self.assertIsNone(candidate["structured"]["price_range"])
        self.assertIsNone(candidate["development"]["price_range"])
        self.assertIsNone(candidate["typed_facts"]["price"].get("amount_min"))
        self.assertNotIn("currency", self._kept(candidate))
        self.assertEqual(db.get_latest_publication_revision(self.slug, "mcp")[
            "payload"]["structured"]["price_range"], approved["structured"]["price_range"])

    def test_a_held_price_is_typed_from_evidence_not_the_build_clock(self):
        """A legacy approved revision has no typed price; the kept string is
        re-typed once, dated by the evidence, so the candidate is reproducible."""
        self._insert_document(text="Two bedroom residences.\n")
        self._price_list(low=3_150_000)
        # The evidence date is the document's, older than the row's creation.
        db.get_conn().execute(
            "UPDATE developments SET created_at='2026-01-01T00:00:00+00:00' "
            "WHERE slug=?", (self.slug,),
        )
        db.get_conn().commit()
        approved = self._fresh_payload()
        approved_range = approved["structured"]["price_range"]
        # A pre-S11 approved revision: a display string, no typed fact.
        approved["structured"].pop("price", None)
        approved.pop("typed_facts", None)
        self._approve(approved)

        # The next sheet prices the same units in dollars.
        self._price_list(currency="USD", low=200_000, as_of="2026-12-01")
        first = catalog.build_candidate_payload(self.slug)
        second = catalog.build_candidate_payload(self.slug)

        kept = self._kept(first)
        self.assertEqual(kept.get("price_range"), "currency_change_pending_review")
        price = first["structured"]["price"]
        self.assertEqual(price["raw"], approved_range)
        self.assertEqual(price["observed_at"], "2026-11-19")
        self.assertEqual(price["observed_at"], second["structured"]["price"]["observed_at"])
        self.assertEqual(first["structured"]["price"],
                         second["structured"]["price"])

    def test_a_currency_change_is_held_and_holds_the_price(self):
        """A pinned currency never moves, nor does the amount pinned with it."""
        self._insert_document(text="Two bedroom residences.\n")
        self._price_list(low=3_150_000)
        self._approve(self._fresh_payload())

        # A later list prices in USD: the candidate must not follow it.
        self._price_list(currency="USD", low=200_000, as_of="2026-12-01")
        candidate = catalog.build_candidate_payload(self.slug)

        self.assertEqual(candidate["structured"]["currency"], "MXN")
        self.assertEqual(candidate["structured"]["price_range"],
                         "3,150,000 - 3,150,000 MXN")
        kept = self._kept(candidate)
        self.assertEqual(kept.get("currency"), "identity_change_requires_review")
        self.assertEqual(kept.get("price_range"), "currency_change_pending_review")
        self.assertNotIn("currency",
                         candidate["structured"]["candidate_basis"]["changed"])
        self.assertNotIn("price_range",
                         candidate["structured"]["candidate_basis"]["changed"])

    def test_a_listing_type_change_is_held_for_review(self):
        mapping = db.add_drive_mapping(self.slug, "folder", "url",
                                       mapping_state="verified", is_current=True)
        binding = {"drive_file_id": "d1", "doc_type": "price_list",
                   "mapping_revision": mapping["revision"]}
        self._insert_document(
            name="pricelist.pdf", doc_type="price_list",
            text="This is a presale development in Tulum.\n")
        db.save_development_sale_class(
            self.slug, sale_class="presale", confidence="high", reasoning=None,
            evidence=[{**binding, "document_hash": "hash-1",
                       "quote": "presale development", "document": "pricelist.pdf"}],
            prompt_version="test",
        )
        approved = self._fresh_payload()
        self.assertEqual(approved["structured"]["listing_type"], "Presale")
        self._approve(approved)

        self._insert_document(md5="hash-2", text="This is a resale development in Tulum.\n")
        db.save_development_sale_class(
            self.slug, sale_class="resale", confidence="high", reasoning=None,
            evidence=[{**binding, "document_hash": "hash-2",
                       "quote": "resale development", "document": "pricelist.pdf"}],
            prompt_version="test",
        )
        candidate = catalog.build_candidate_payload(self.slug)

        self.assertEqual(candidate["structured"]["listing_type"], "Presale")
        self.assertEqual(self._kept(candidate).get("listing_type"),
                         "classification_change_requires_review")
        self.assertNotIn("listing_type",
                         candidate["structured"]["candidate_basis"]["changed"])

    def test_an_unchanged_currency_is_not_held_and_does_not_hold_the_price(self):
        self._insert_document(text="Two bedroom residences.\n")
        self._extract({"price_range": "3,150,000 MXN", "currency": "MXN"})
        self._approve(self._fresh_payload())
        self._extract({"price_range": "3,150,000 MXN", "currency": "MXN"})
        candidate = catalog.build_candidate_payload(self.slug)

        kept = self._kept(candidate)
        self.assertNotIn("currency", kept)
        self.assertNotIn("price_range", kept)
        self.assertNotIn("currency",
                         candidate["structured"]["candidate_basis"]["changed"])

    def test_a_new_price_with_unchanged_currency_still_reports_changed(self):
        self._insert_document(text="Two bedroom residences.\n")
        self._price_list(low=3_150_000)
        self._approve(self._fresh_payload())
        self._price_list(low=3_500_000, as_of="2026-12-01")
        candidate = catalog.build_candidate_payload(self.slug)

        self.assertEqual(candidate["structured"]["price_range"],
                         "3,500,000 - 3,500,000 MXN")
        self.assertIn("price_range",
                      candidate["structured"]["candidate_basis"]["changed"])
        self.assertNotIn("currency", self._kept(candidate))

    def test_an_approved_omission_is_not_resurrected(self):
        self._insert_document(text="A residential development in Tulum.\n")
        self._extract({"price_range": "3,150,000 MXN", "currency": "MXN"})
        approved = self._fresh_payload()
        # The approved review omitted bathrooms: no value in the approved payload.
        self.assertIsNone(approved["structured"]["bathrooms"])
        self._approve(approved)

        # The fresh composition also withholds bathrooms (no observation).
        self._extract({"price_range": "3,150,000 MXN", "currency": "MXN"})
        candidate = catalog.build_candidate_payload(self.slug)

        self.assertIsNone(candidate["structured"]["bathrooms"])
        self.assertNotIn("bathrooms", self._kept(candidate))


class CandidateWiringTest(_Base):
    def test_draft_generation_and_auto_update_use_the_candidate_builder(self):
        self._insert_document()
        self._extract({"price_range": "3,150,000 MXN", "currency": "MXN"})
        with mock.patch.object(
                catalog, "build_candidate_payload",
                wraps=catalog.build_candidate_payload) as spy:
            operations_service.build_mcp_generated_payload(self.slug)
            self.assertEqual(spy.call_count, 1)

    def test_generate_mcp_draft_delegates_to_the_candidate_generated_payload(self):
        self._insert_document()
        self._extract({"price_range": "3,150,000 MXN", "currency": "MXN"})
        with mock.patch.object(
                operations_service, "build_mcp_generated_payload",
                wraps=operations_service.build_mcp_generated_payload) as spy:
            operations_service.generate_mcp_draft(self.slug, actor="test")
            self.assertGreaterEqual(spy.call_count, 1)

    def test_automatic_update_uses_the_candidate_generated_payload(self):
        self._insert_document()
        with mock.patch.object(operations_service, "live_consumer_items",
                               return_value={"wix": True}), \
             mock.patch.object(operations_service.db, "get_documents",
                               return_value=[{"drive_file_id": "d1"}]), \
             mock.patch.object(operations_service, "build_mcp_generated_payload",
                               return_value={"development": {}}) as spy, \
             mock.patch.object(operations_service, "listing_publication_preflight",
                               return_value={"ready": False, "blockers": []}):
            operations_service.queue_automatic_listing_update(self.slug)
            spy.assert_called_once_with(self.slug)

    def test_the_consumer_read_path_does_not_use_the_candidate_builder(self):
        self._insert_document()
        self._extract({"price_range": "3,150,000 MXN", "currency": "MXN"})
        self._approve(self._fresh_payload())
        dev = db.get_development(self.slug)
        with mock.patch.object(
                catalog, "build_candidate_payload",
                wraps=catalog.build_candidate_payload) as spy:
            catalog.build_payload(dev, include_published=True)
            operations_service.build_mcp_generated_payload(self.slug)
            self.assertEqual(spy.call_count, 1)  # only the candidate path called it


if __name__ == "__main__":
    unittest.main()
