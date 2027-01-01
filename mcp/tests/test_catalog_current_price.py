"""`catalog.with_current_price`: a site write states today's price, not the frozen one."""
import copy
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from mcp_server import catalog, facts, freshness, operations_service, price_history, wix_service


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

    def test_reused_copy_refreshes_price_date_confidence_then_withdraws_every_view(self):
        dev = {"slug": "example", "price_range": "888,000 USD"}
        payload = copy.deepcopy(PUBLISHED)
        payload["development"]["price_history"] = {"points": [319000]}
        payload["typed_facts"] = {"price": payload["structured"]["price"]}
        frozen = {"intro_html": "Original", "confidence": {
            "level": "high", "reasons": ["no current price list"]}}
        today = datetime.now(timezone.utc).date()
        old = (today - timedelta(days=91)).isoformat()
        raw = "1,000,000 - 2,000,000 MXN"
        price = dict(raw=raw, shape="range", source_kind="price_list", source_id="sheet",
                     observed_at=old, amount_min=1000000, amount_max=2000000,
                     currency="MXN", subject_kind="development")
        draft = _draft(price, price_range=raw, currency="MXN")
        draft["price_per_sqm"] = {"values": {"studio": 50000}}
        state = {"state": freshness.FRESH}
        with mock.patch.object(catalog, "build_payload", return_value=draft), \
                mock.patch.object(freshness, "state_for", return_value=state), \
                mock.patch.object(wix_service.currency_module, "convert",
                                  side_effect=lambda n, *_: n / 20), \
                mock.patch.object(price_history.currency, "get_rate", return_value=20):
            result = operations_service._publication_price(dev, payload, frozen)
            self.assertEqual(result["typed_facts"]["price"], price)
            self.assertEqual(frozen["price_source_document_id"], "sheet")
            self.assertEqual(frozen["price_source_as_of"], old)
            self.assertEqual(frozen["listing_currency"], "MXN")
            self.assertEqual(frozen["confidence"]["level"], "medium")
            for k in ("notice", "noticeEs"):
                self.assertIn(old, frozen[k])
            self.assertEqual(price_history.snapshot(dev, result)["price_min"], 1000000)
            delivered = wix_service._delivered_price(facts.structured_price(result["structured"]))
            self.assertEqual((delivered["currency"], delivered["amount_min"],
                              delivered["amount_max"]), ("USD", 50000, 100000))
            state.update(state=freshness.EXPIRED, source_state="unreachable")
            withdrawn = operations_service._publication_price(dev, result, frozen)
            self.assertEqual(frozen["confidence"]["level"], "low")
            self.assertIsNone(frozen["listing_price_min"])
            self.assertIsNone(withdrawn["typed_facts"]["price"]["amount_min"])
            self.assertIsNone(price_history.snapshot(dev, withdrawn)["price_min"])
            self.assertEqual(withdrawn["development"]["price_history"], {})
            self.assertEqual(withdrawn["price_per_sqm"], {})
            self.assertEqual(withdrawn["structured"]["price_reason"], "source_expired_not_shared")
            state.clear()
            state["state"] = freshness.FRESH
            price["observed_at"] = today.isoformat()
            operations_service._publication_price(dev, withdrawn, frozen)
            self.assertEqual(frozen["confidence"]["level"], "high")
            self.assertEqual(frozen["confidence"]["reasons"], [])
            self.assertIsNone(frozen["notice"])
            self.assertIsNone(frozen["noticeEs"])
            self.assertEqual(frozen["intro_html"], "Original")
            self.assertEqual(payload["typed_facts"]["price"]["amount_min"], 319000)

    def test_unit_asks_keep_exact_scope_and_currency(self):
        for source, status in (("operator", "Presale"), ("brochure", "Resale")):
            price = dict(raw="319,000 MXN", shape="exact", amount_min=319000, amount_max=319000,
                         source_kind=source, scope="unit", subject_kind="unit", currency="MXN",
                         source_id="brochure" if source == "brochure" else None,
                         observed_at="2026-12-01")
            draft = _draft(price, currency="MXN", price_range=price["raw"])
            draft["structured"]["subject_kind"] = "unit"
            frozen = {}
            with mock.patch.object(freshness, "state_for", return_value={"state": freshness.FRESH}), \
                    mock.patch.object(catalog, "build_payload", return_value=draft):
                applied = operations_service._apply_verified_facts_to_payload(draft, {})
                payload = operations_service._publication_price(
                    {"slug": "home", "status": status}, applied, frozen)
            self.assertEqual(frozen["price_source"], source)
            self.assertEqual(frozen["price_source_document_id"], price["source_id"])
            self.assertEqual((frozen["listing_currency"], frozen["listing_price_min"]),
                             ("MXN", 319000))
            with mock.patch.object(wix_service.currency_module, "convert",
                                   side_effect=lambda n, *_: n / 20):
                delivered = wix_service._delivered_price(payload["structured"]["price"])
            self.assertEqual((delivered["shape"], delivered["currency"], delivered["amount_min"]),
                             ("exact", "USD", 15950))

    def test_undated_is_withheld_without_reporting_a_lost_share(self):
        dev = {"slug": "example"}
        frozen = {"confidence": {"level": "high"}}
        with mock.patch.object(freshness, "state_for", return_value={"state": freshness.EXPIRED}), \
                mock.patch.object(catalog, "build_payload", return_value=PUBLISHED):
            result = operations_service._publication_price(dev, PUBLISHED, frozen)
        self.assertEqual(result["structured"]["price_reason"], "undated_source")
        self.assertEqual(frozen["confidence"]["reasons"], ["no dated price list or brochure"])


if __name__ == "__main__":
    unittest.main()
