"""Regression coverage for printed price options through catalog and drafts."""

import unittest

from mcp_server import catalog, db, operations_service, price_sqm
import test_operations_service as operations_tests


class PriceTermsCatalogTest(unittest.TestCase):
    def setUp(self):
        operations_tests.OperationsDbTest.setUp(self)
        operations_tests.OperationsDbTest.add_ready_dev(self)
        db.upsert_document({
            "dev_slug": "alpha", "drive_file_id": "price-sheet",
            "drive_name": "Current prices.pdf", "doc_type": "price_list",
            "mime_type": "application/pdf", "local_path": str(self.storage / "brochure.pdf"),
            "md5": "price-sheet-md5", "modified_time": "2026-11-01T00:00:00Z",
        })
        reading = price_sqm._apply_transcribed_units({
            "currency": "MXN", "currency_quote": "MXN",
            "units": [{
                "unit": "A", "type": "1_bed", "area_m2": 50, "price": None,
                "currency": "MXN",
                "price_options": [
                    {"kind": "financing", "amount": 2_400_000,
                     "quote": "$2,400,000", "condition_quote": "20% down, 80% delivery."},
                    {"kind": "cash", "amount": 2_100_000,
                     "quote": "$2,100,000", "condition_quote": "Cash only."},
                ],
            }],
        }, source_text="MXN A 50 $2,400,000 $2,100,000. 20% down, 80% delivery. Cash only.",
            vision=False)
        reading["reader"] = "text@" + price_sqm.PRICE_READER_VERSION
        price_sqm.store_price_sqm(
            "alpha", "price-sheet", reading, source_md5="price-sheet-md5")

    def tearDown(self):
        operations_tests.OperationsDbTest.tearDown(self)

    def test_catalog_and_materialized_draft_preserve_option_terms(self):
        payload = catalog.build_payload(db.get_development("alpha"), include_published=False)
        terms = payload["structured"]["price"]["terms"]
        self.assertEqual(terms[0]["price_options"][0]["condition_quote"],
                         "20% down, 80% delivery.")

        draft = operations_service.generate_mcp_draft("alpha")
        materialized = operations_service.get_mcp_draft("alpha")
        self.assertEqual(materialized["effective_payload"]["structured"]["price"]["terms"], terms)
        self.assertEqual(draft["generated_payload"]["structured"]["price"]["terms"], terms)
        self.assertEqual(terms[0]["currency_basis"], "printed")
        self.assertEqual(terms[0]["list_date"], "2026-11-01")
        preflight = operations_service.listing_publication_preflight("alpha", materialize=True)
        for key in ("mcp_generated", "mcp_effective"):
            self.assertEqual(preflight[key]["structured"]["price"]["terms"], terms)
