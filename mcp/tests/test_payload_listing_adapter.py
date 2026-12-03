# -*- coding: utf-8 -*-
"""The Casamigo adapter's field map is pure and its receipts are real.

`payload_listing.py` was the only adapter with no extraction in its import
closure, and the only one with no publication receipt. These tests pin both, per
`ADAPTERS.md` §1 and §3.6: a field map that performs no I/O, a stable identity, and
a revision recorded for everything sent.
"""
from __future__ import annotations

import unittest
from unittest import mock

from mcp_server import payload_listing


def _dev(**over):
    dev = {"slug": "test-dev", "name": "Test Dev", "location": "Playa del Carmen",
           "delivery": "2027", "property_type": "Condo"}
    dev.update(over)
    return dev


def _payload(**structured_over):
    structured = {
        "price_range": "5,000,000 - 6,000,000",
        "currency": "MXN",
        "description": "A development in Playa del Carmen.",
        "size_m2_min": 80,
        "size_m2_max": 120,
        "bedrooms_min": 2,
        "bedrooms_max": 3,
        "delivery_status": "ready",
        "listing_type": "Presale",
    }
    structured.update(structured_over)
    return {"structured": structured, "size_m2_min": 80, "size_m2_max": 120,
            "price_per_sqm": {"currency": "MXN", "values": {"2_bed": 60000}}}


class PureFieldMapTest(unittest.TestCase):
    def test_slug_is_computed_without_network(self):
        """No bearer means no probe: the field map must work offline."""
        self.assertEqual(payload_listing.listing_slug(_dev()), "test-dev-playa-del-carmen")

    def test_slug_falls_back_to_the_base_when_no_city(self):
        self.assertEqual(payload_listing.listing_slug(_dev(location="")), "test-dev")

    def test_product_reads_only_the_payload(self):
        product = payload_listing.build_product(_dev(), _payload(), 500_000_00)
        self.assertEqual(product["slug"], "test-dev")
        self.assertEqual(product["title"], "Test Dev")
        self.assertEqual(product["currency"], "USD")
        self.assertEqual(product["location"]["city"], "Playa del Carmen")

    def test_price_is_converted_not_copied(self):
        product = payload_listing.build_product(_dev(), _payload(), 500_000_00)
        # The source is MXN; the product states USD minor units.
        self.assertEqual(product["priceMinor"], 500_000_00)

    def test_the_geocoded_address_reaches_the_product(self):
        """It was on the development row and never carried across.

        A listing could name a city and a zone but not where the building is.
        """
        dev = _dev(gmaps_formatted_address="Aldea Zamá Premium, 77760 Tulum, Q.R.")
        product = payload_listing.build_product(dev, _payload(), None)
        self.assertEqual(product["location"]["address"],
                         "Aldea Zamá Premium, 77760 Tulum, Q.R.")

    def test_the_description_becomes_a_lexical_body(self):
        """`body` is richText, so it must be EditorState, not HTML.

        Only `summary` (1,000 chars) and the SEO meta were ever written, so the
        page's own body stayed empty and a full listing read as a paragraph.
        """
        payload = _payload(description="First paragraph.\n\nSecond paragraph.")
        product = payload_listing.build_product(_dev(), payload, None)
        root = product["body"]["root"]
        self.assertEqual(root["type"], "root")
        paragraphs = root["children"]
        self.assertEqual(len(paragraphs), 2)
        self.assertEqual(paragraphs[0]["type"], "paragraph")
        self.assertEqual(paragraphs[0]["children"][0]["text"], "First paragraph.")
        self.assertEqual(paragraphs[1]["children"][0]["text"], "Second paragraph.")

    def test_a_missing_description_omits_the_body(self):
        payload = _payload(description="")
        product = payload_listing.build_product(_dev(), payload, None)
        self.assertNotIn("body", product)

    def test_missing_price_is_omitted(self):
        payload = _payload()
        payload["structured"].pop("price_range")
        low, _ = payload_listing.usd_price(payload["structured"], _dev())
        self.assertIsNone(low)

    def test_facts_carry_the_typed_values(self):
        facts = payload_listing.build_facts(_dev(), _payload(), 500_000_00)
        keys = {fact["key"] for fact in facts}
        self.assertIn("size-m2-min", keys)
        self.assertIn("bedrooms-min", keys)
        for fact in facts:
            self.assertIsNotNone(fact["value"])
            self.assertIn(fact["type"], {"number", "text"})

    def test_facts_omit_missing_values(self):
        payload = _payload()
        for key in ("bedrooms_min", "bedrooms_max", "size_m2_min", "size_m2_max"):
            payload["structured"].pop(key, None)
            payload.pop(key, None)
        keys = {fact["key"] for fact in payload_listing.build_facts(_dev(), payload, None)}
        self.assertNotIn("bedrooms-min", keys)

    def test_hash_is_stable_and_content_addressed(self):
        product = payload_listing.build_product(_dev(), _payload(), 500_000_00)
        facts = payload_listing.build_facts(_dev(), _payload(), 500_000_00)
        first = payload_listing.payload_hash(product, facts)
        second = payload_listing.payload_hash(dict(product), list(facts))
        self.assertEqual(first, second)
        self.assertNotEqual(first, payload_listing.payload_hash({**product, "title": "Other"}, facts))


class ReceiptTest(unittest.TestCase):
    def test_a_publish_records_what_it_sent(self):
        with mock.patch.object(payload_listing, "call",
                               return_value=(200, {"document": {"id": "prod-1"}})), \
             mock.patch.object(payload_listing, "read",
                               return_value={"documentHash": "h"}), \
             mock.patch.object(payload_listing, "upload", return_value=None), \
             mock.patch("mcp_server.db.record_publication",
                        return_value={"id": 7}) as record:
            result = payload_listing.write_listing(
                _dev(), _payload(), [], "bearer", publish=False, logger=lambda *_: None,
            )
        self.assertEqual(result["productId"], "prod-1")
        self.assertEqual(result["receiptId"], 7)
        args, kwargs = record.call_args
        self.assertEqual(args[0], "test-dev")
        self.assertEqual(args[1], "casamigo")
        self.assertTrue(kwargs["content_hash"])
        self.assertEqual(kwargs["remote_item_id"], "prod-1")

    def test_a_draft_is_receipted_as_drafted_not_published(self):
        with mock.patch.object(payload_listing, "call",
                               return_value=(200, {"document": {"id": "prod-2"}})), \
             mock.patch.object(payload_listing, "read",
                               return_value={"documentHash": "h"}), \
             mock.patch.object(payload_listing, "upload", return_value=None), \
             mock.patch("mcp_server.db.record_publication",
                        return_value={"id": 8}) as record:
            payload_listing.write_listing(
                _dev(), _payload(), [], "bearer", publish=False, logger=lambda *_: None,
            )
        self.assertEqual(record.call_args.kwargs["status"], "drafted")

    def test_a_receipt_failure_does_not_undo_a_written_product(self):
        with mock.patch.object(payload_listing, "call",
                               return_value=(200, {"document": {"id": "prod-3"}})), \
             mock.patch.object(payload_listing, "read",
                               return_value={"documentHash": "h"}), \
             mock.patch.object(payload_listing, "upload", return_value=None), \
             mock.patch("mcp_server.db.record_publication",
                        side_effect=RuntimeError("db down")):
            result = payload_listing.write_listing(
                _dev(), _payload(), [], "bearer", publish=False, logger=lambda *_: None,
            )
        self.assertEqual(result["productId"], "prod-3")
        self.assertIn("receiptError", result)


class UpdateTest(unittest.TestCase):
    def test_a_second_publish_updates_instead_of_colliding(self):
        """The product is keyed by slug; a re-publish must not fail on 409."""
        existing = {"id": "prod-9", "slug": "test-dev-playa-del-carmen"}
        with mock.patch.object(payload_listing, "_existing_product", return_value=existing), \
             mock.patch.object(payload_listing, "read",
                               return_value={"documentHash": "h"}), \
             mock.patch.object(payload_listing, "call",
                               return_value=(200, {"document": {"id": "prod-9"}})) as call, \
             mock.patch("mcp_server.db.record_publication", return_value={"id": 1}):
            payload_listing.write_listing(
                _dev(), _payload(), [], "bearer", publish=False, logger=lambda *_: None,
            )
        operations = [c.args[1]["operation"] for c in call.call_args_list
                      if isinstance(c.args[1], dict) and "operation" in c.args[1]]
        self.assertIn("update", operations)
        # The product is updated, never re-created; attribute creates are expected.
        product_operations = [
            c.args[1]["operation"] for c in call.call_args_list
            if isinstance(c.args[1], dict)
            and (c.args[1].get("data") or {}).get("collection") is None
            and (c.args[1].get("data") or {}).get("slug") == existing["slug"]
        ]
        self.assertEqual(product_operations, ["update"])

    def test_a_new_listing_is_created(self):
        with mock.patch.object(payload_listing, "_existing_product", return_value=None), \
             mock.patch.object(payload_listing, "read",
                               return_value={"documentHash": "h"}), \
             mock.patch.object(payload_listing, "call",
                               return_value=(200, {"document": {"id": "prod-new"}})) as call, \
             mock.patch("mcp_server.db.record_publication", return_value={"id": 1}):
            payload_listing.write_listing(
                _dev(), _payload(), [], "bearer", publish=False, logger=lambda *_: None,
            )
        operations = [c.args[1]["operation"] for c in call.call_args_list
                      if isinstance(c.args[1], dict) and "operation" in c.args[1]]
        self.assertIn("create", operations)

    def test_a_refused_image_upload_fails_the_listing(self):
        """A tenant that refuses media must fail loudly, not publish empty.

        `upload` returned None on any HTTP error, so `write_listing` recorded a
        successful draft with `images=0` while nothing had reached the media
        library. Casamigo served listings with no gallery for ten days because of
        it, and the only signal was a zero in a log line.
        """
        with mock.patch.object(payload_listing, "_existing_product", return_value=None), \
             mock.patch.object(payload_listing, "read", return_value={"documentHash": "h"}), \
             mock.patch.object(payload_listing, "call",
                               return_value=(200, {"document": {"id": "prod-new"}})), \
             mock.patch.object(payload_listing.urllib.request, "urlopen",
                               side_effect=_refuse_upload_after_source), \
             mock.patch("mcp_server.db.record_publication", return_value={"id": 1}):
            with self.assertRaises(RuntimeError) as caught:
                payload_listing.write_listing(
                    _dev(), _payload(),
                    [{"url": "https://example.test/photo.webp", "caption": "A photo"}],
                    "bearer", publish=False, logger=lambda *_: None,
                )
        self.assertIn("media upload failed", str(caught.exception))
        self.assertIn(":gallery:0", str(caught.exception))


def _refuse_upload_after_source(request, *args, **kwargs):
    """Serve the source image, then refuse the tenant upload."""
    import io
    if request.full_url.startswith("https://example.test/"):
        response = io.BytesIO(b"\x89PNG\r\n\x1a\nphoto")
        response.__enter__ = lambda: response
        response.__exit__ = lambda *_: False
        return response
    raise payload_listing.urllib.error.HTTPError(
        request.full_url, 500, "Server Error", {}, None)


if __name__ == "__main__":
    unittest.main()
