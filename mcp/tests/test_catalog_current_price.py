"""`catalog.with_current_price`: a site write states today's price, not the frozen one."""
import unittest
from unittest import mock

from mcp_server import catalog


PUBLISHED = {
    "structured": {
        "subject_kind": "development",
        "price": {"source_kind": "brochure", "amount_min": 319000.0,
                  "amount_max": 319000.0, "currency": "USD", "shape": "from"},
        "price_range": "from 319,000 USD",
        "currency": "USD",
        "currency_source": "model",
        "price_observations": [{"source_kind": "brochure"}],
        "bedrooms_min": 2,
    },
    "development": {"name": "Example"},
}


def _draft(price, **extra):
    structured = {"price": price, "price_range": extra.pop("price_range", ""),
                  "currency": extra.pop("currency", None),
                  "currency_source": "none", "price_rejected": [],
                  "price_reason": extra.pop("price_reason", None),
                  "bedrooms_min": 3}
    return {"structured": structured, "development": {"name": "Draft"}}


class WithCurrentPriceTest(unittest.TestCase):
    def setUp(self):
        patches = [
            mock.patch.object(catalog.db, "subject_identity",
                              return_value={"subject_kind": "development"}),
            mock.patch("mcp_server.wix_content.is_rental_listing", return_value=False),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_no_current_list_withdraws_the_frozen_brochure_price(self):
        on_request = {"shape": "unknown", "amount_min": None, "amount_max": None,
                      "reason": "no price observation"}
        with mock.patch.object(catalog, "build_payload",
                               return_value=_draft(on_request,
                                                   price_reason="no price observation")) as build:
            result = catalog.with_current_price({"slug": "magia-102g"}, PUBLISHED)
        build.assert_called_once_with({"slug": "magia-102g"}, include_published=False)
        structured = result["structured"]
        self.assertEqual(structured["price"], on_request)
        self.assertEqual(structured["price_range"], "")
        self.assertIsNone(structured["currency"])
        self.assertEqual(structured["price_reason"], "no price observation")
        # The draft composed no observation list, so the frozen one goes too.
        self.assertNotIn("price_observations", structured)
        # Only the price moves: every other approved fact is kept.
        self.assertEqual(structured["bedrooms_min"], 2)
        self.assertEqual(result["development"], {"name": "Example"})
        # The publication itself is not mutated.
        self.assertEqual(PUBLISHED["structured"]["price"]["amount_min"], 319000.0)

    def test_a_list_read_after_publication_is_stated(self):
        current = {"source_kind": "price_list", "amount_min": 3071326.0,
                   "amount_max": 10690669.0, "currency": "MXN", "shape": "range"}
        with mock.patch.object(catalog, "build_payload",
                               return_value=_draft(current, currency="MXN",
                                                   price_range="3,071,326 - 10,690,669 MXN")):
            result = catalog.with_current_price({"slug": "kolmena"}, PUBLISHED)
        self.assertEqual(result["structured"]["price"], current)
        self.assertEqual(result["structured"]["currency"], "MXN")
        self.assertEqual(result["structured"]["price_range"], "3,071,326 - 10,690,669 MXN")

    def test_unit_keeps_its_approved_asking_price(self):
        unit = {**PUBLISHED, "structured": {**PUBLISHED["structured"], "subject_kind": "unit"}}
        with mock.patch.object(catalog, "build_payload") as build:
            self.assertIs(catalog.with_current_price({"slug": "aak-g01"}, unit), unit)
        build.assert_not_called()

    def test_rental_is_left_alone(self):
        with mock.patch("mcp_server.wix_content.is_rental_listing", return_value=True), \
                mock.patch.object(catalog, "build_payload") as build:
            self.assertIs(catalog.with_current_price({"slug": "villa-rental"}, PUBLISHED),
                          PUBLISHED)
        build.assert_not_called()


if __name__ == "__main__":
    unittest.main()
