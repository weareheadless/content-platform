# -*- coding: utf-8 -*-
"""Isolated tests for the source-side Step 11 ingestion client primitives.

No test opens the catalog database or performs network I/O: SQLite is an
in-memory/temporary connection passed directly to the ledger, and every client
uses an injected transport.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import sqlite3
import tempfile
import unittest

from mcp_server import ingestion_client as ic


SITE = "costa-atlas-demo"
TOKEN = "test-token-not-secret"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _item(external_id: str = "jade", revision: int = 1) -> dict:
    return {
        "externalId": external_id,
        "revision": revision,
        "withdrawn": False,
        "replacementSourceId": None,
        "facts": {
            "developer": "Developer",
            "price": {"from": 250000, "to": 420000, "currency": "USD"},
            "lat": 20.2114,
            "lng": -87.4298,
            "locationPrecision": "place",
        },
        "copy": {
            "en": {"title": "Jade", "summary": "Summary", "brief": "Brief",
                   "notices": []},
            "es": {"title": "Jade", "summary": "Resumen", "brief": "Texto",
                   "notices": []},
        },
        "media": [
            {
                "sha256": "a" * 64,
                "url": "https://static.casamigo.net/property-images/jade/1.webp",
                "kind": "property",
                "category": "exterior",
                "is_real_estate": True,
                "score": 0.94,
                "rank": 1,
                "width": 1800,
                "height": 1200,
                "mime": "image/webp",
                "order": 0,
                "caption": {"en": "Facade", "es": None},
                "alt": {"en": "Jade facade", "es": None},
                "source_page": "https://developer.example/jade",
                "captured_at": "2025-08-11T14:36:53Z",
                "usage_provenance": "developer-brochure:jade-2025-08",
            }
        ],
        "coverIndex": 0,
        "constructionUpdates": [
            {
                "sha256": "b" * 64,
                "url": "https://static.casamigo.net/property-images/jade/obra.jpg",
                "kind": "property",
                "category": "construction",
                "is_real_estate": True,
                "score": 0.81,
                "rank": 1,
                "width": 1600,
                "height": 1200,
                "mime": "image/jpeg",
                "order": 0,
                "caption": {"en": "Construction", "es": None},
                "alt": {"en": "Jade construction", "es": None},
                "source_page": "https://developer.example/jade/updates",
                "captured_at": "2026-12-10T16:00:00Z",
                "usage_provenance": "developer-update:jade-2026-12-10",
            }
        ],
    }


class CanonicalJsonTest(unittest.TestCase):
    def test_rfc8785_number_and_structure_vector(self):
        value = {
            "b": 1,
            "a": [True, None, 4.50, 2e-3, 1e30,
                  333333333.33333329, 1e-6, 1e-7, -0.0],
        }
        self.assertEqual(
            ic.canonical_json(value),
            '{"a":[true,null,4.5,0.002,1e+30,333333333.3333333,'
            '0.000001,1e-7,0],"b":1}',
        )

    def test_object_keys_sort_by_utf16_code_units(self):
        emoji = "\U0001f600"  # U+1F600 -> UTF-16 D83D DE00
        private_use = "\ue000"  # U+E000 -> UTF-16 E000 (codepoint lower)
        self.assertEqual(
            ic.canonical_json({private_use: 1, emoji: 2}),
            '{"' + emoji + '":2,"' + private_use + '":1}',
        )

    def test_string_escaping_is_minimal_and_non_ascii_is_literal(self):
        value = "a\b\f\n\r\t\"\\é/</script>"
        self.assertEqual(
            ic.canonical_json(value),
            '"a\\b\\f\\n\\r\\t\\"\\\\é/</script>"',
        )

    def test_canonical_hash_is_independent_of_insertion_order(self):
        self.assertEqual(
            ic.sha256_canonical({"a": 1, "b": 2}),
            ic.sha256_canonical({"b": 2, "a": 1}),
        )
        self.assertEqual(
            ic.sha256_canonical({"a": 1, "b": 2}),
            _sha('{"a":1,"b":2}'),
        )

    def test_rejects_values_outside_json_and_iana_utf8(self):
        with self.assertRaises(ic.ValidationError):
            ic.canonical_json(float("nan"))
        with self.assertRaises(ic.ValidationError):
            ic.canonical_json(float("inf"))
        with self.assertRaises(ic.ValidationError):
            ic.canonical_json({1: "non-string key"})
        with self.assertRaises(ic.ValidationError):
            ic.canonical_json("\ud800")
        with self.assertRaises(ic.ValidationError):
            ic.canonical_json({1, 2})


class SemanticHashTest(unittest.TestCase):
    def test_transport_media_urls_are_excluded_and_input_is_not_mutated(self):
        original = _item()
        before = copy.deepcopy(original)
        changed = copy.deepcopy(original)
        changed["media"][0]["url"] = "https://static.casamigo.net/other/name.webp"
        changed["constructionUpdates"][0]["url"] = (
            "https://static.casamigo.net/other/obra-new.jpg")
        self.assertEqual(
            ic.semantic_item_hash(original),
            ic.semantic_item_hash(changed),
        )
        self.assertEqual(original, before)
        payload = ic.semantic_item_payload(original)
        self.assertNotIn("url", payload["media"][0])
        self.assertNotIn("url", payload["constructionUpdates"][0])
        self.assertEqual(payload["media"][0]["sha256"], "a" * 64)

    def test_url_omitted_and_present_hash_the_same(self):
        with_url = _item()
        without_url = copy.deepcopy(with_url)
        del without_url["media"][0]["url"]
        self.assertEqual(
            ic.semantic_item_hash(with_url),
            ic.semantic_item_hash(without_url),
        )

    def test_semantic_fields_remain_in_the_hash(self):
        base = _item()
        base_hash = ic.semantic_item_hash(base)
        mutations = [
            lambda value: value["media"][0].__setitem__("sha256", "c" * 64),
            lambda value: value["media"][0]["alt"].__setitem__("en", "Other"),
            lambda value: value["media"][0].__setitem__("order", 1),
            lambda value: value["facts"]["price"].__setitem__("from", 300000),
            lambda value: value["constructionUpdates"][0].__setitem__(
                "captured_at", "2026-12-11T16:00:00Z"),
            lambda value: value["media"][0].__setitem__(
                "source_page", "https://developer.example/other"),
        ]
        for mutate in mutations:
            changed = copy.deepcopy(base)
            mutate(changed)
            self.assertNotEqual(base_hash, ic.semantic_item_hash(changed))

    def test_body_hash_is_canonical_json_hash(self):
        envelope = ic.build_batch_envelope(
            [_item()], mode="replace", sent_at="2026-12-21T12:00:00Z")
        self.assertEqual(
            ic.body_hash(envelope),
            _sha(ic.canonical_json(envelope)),
        )


class RevisionLedgerTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.ledger = ic.RevisionLedger(self.conn, site_id=SITE)

    def tearDown(self):
        self.conn.close()

    def test_content_media_and_tombstone_share_one_sequence(self):
        self.assertEqual(self.ledger.next_revision("jade"), 1)
        content = self.ledger.record_item(_item("jade", 1))
        self.assertEqual(content["revision"], 1)
        self.assertEqual(content["kind"], "content")
        self.assertFalse(content["withdrawn"])
        self.assertEqual(self.ledger.next_revision("jade"), 2)

        media_only = _item("jade", 2)
        media_only["media"][0]["order"] = 1
        recorded_media = self.ledger.record_item(media_only, kind="media")
        self.assertEqual(recorded_media["revision"], 2)
        self.assertEqual(recorded_media["kind"], "media")

        tombstone = {
            "externalId": "jade",
            "revision": 3,
            "withdrawn": True,
            "replacementSourceId": None,
        }
        recorded_tombstone = self.ledger.record_item(tombstone)
        self.assertEqual(recorded_tombstone["revision"], 3)
        self.assertEqual(recorded_tombstone["kind"], "withdrawal")
        self.assertTrue(recorded_tombstone["withdrawn"])
        self.assertEqual(
            recorded_tombstone["semanticHash"],
            ic.semantic_item_hash(tombstone),
        )
        self.assertEqual(self.ledger.next_revision("jade"), 4)

        history = self.ledger.history("jade")
        self.assertEqual([entry["revision"] for entry in history], [1, 2, 3])
        self.assertEqual(
            [entry["kind"] for entry in history],
            ["content", "media", "withdrawal"],
        )
        self.assertEqual(
            self.ledger.current("jade")["revision"], 3)

    def test_gaps_are_allowed_and_backward_or_duplicate_revisions_fail(self):
        first = self.ledger.record(
            "jade", semantic_hash="1" * 64, revision=5)
        self.assertEqual(first["revision"], 5)
        self.assertEqual(self.ledger.next_revision("jade"), 6)
        self.ledger.record("jade", semantic_hash="2" * 64, revision=9)
        self.assertEqual(self.ledger.next_revision("jade"), 10)
        for bad in (9, 8, 1, 0, -1, True):
            with self.assertRaises(ic.ValidationError):
                self.ledger.record(
                    "jade", semantic_hash="3" * 64, revision=bad)
        self.assertEqual(self.ledger.current("jade")["revision"], 9)

    def test_validation_refuses_bad_hashes_kinds_and_scope(self):
        with self.assertRaises(ic.ValidationError):
            self.ledger.record("jade", semantic_hash="not-a-hash")
        with self.assertRaises(ic.ValidationError):
            self.ledger.record(
                "jade", semantic_hash="A" * 64, kind="other")
        # Uppercase hex is normalized to lowercase.
        record = self.ledger.record("jade", semantic_hash="A" * 64)
        self.assertEqual(record["semantic_hash"], "a" * 64)
        with self.assertRaises(ic.ValidationError):
            ic.RevisionLedger(self.conn, site_id="")
        with self.assertRaises(ic.ValidationError):
            ic.RevisionLedger(None, site_id=SITE)

    def test_scopes_are_isolated_by_site_and_source(self):
        other_site = ic.RevisionLedger(self.conn, site_id="other-site")
        other_source = ic.RevisionLedger(
            self.conn, site_id=SITE, source="other-source")
        self.ledger.record_item(_item("jade", 1))
        self.assertEqual(other_site.next_revision("jade"), 1)
        self.assertEqual(other_source.next_revision("jade"), 1)
        self.assertEqual(other_site.reconcile_items(), [])
        self.assertEqual(len(self.ledger.reconcile_items()), 1)

    def test_reconcile_items_returns_latest_semantic_hash_per_item(self):
        self.ledger.record_item(_item("zeta", 1))
        self.ledger.record_item(_item("alpha", 2))
        latest = _item("alpha", 4)
        latest["facts"]["developer"] = "Changed"
        self.ledger.record_item(latest)
        digest = self.ledger.reconcile_items()
        self.assertEqual(
            [entry["externalId"] for entry in digest], ["alpha", "zeta"])
        self.assertEqual([entry["revision"] for entry in digest], [4, 1])
        self.assertEqual(digest[0]["semanticHash"],
                         ic.semantic_item_hash(latest))

    def test_records_persist_across_connections_when_caller_commits(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "catalog.sqlite")
            first = sqlite3.connect(path)
            try:
                ledger = ic.RevisionLedger(first, site_id=SITE)
                ledger.record_item(_item("jade", 1))
                first.commit()
            finally:
                first.close()
            second = sqlite3.connect(path)
            try:
                reopened = ic.RevisionLedger(second, site_id=SITE)
                self.assertEqual(reopened.current("jade")["revision"], 1)
            finally:
                second.close()

    def test_record_item_requires_item_revision_only_when_present_else_assigns(self):
        item = _item("jade", 1)
        del item["revision"]
        recorded = self.ledger.record_item(item)
        self.assertEqual(recorded["revision"], 1)
        self.assertEqual(
            recorded["semanticHash"],
            ic.semantic_item_hash({**item, "revision": 1}),
        )
        # A second call without an item revision allocates the next revision.
        self.assertEqual(self.ledger.record_item(item)["revision"], 2)
        with self.assertRaises(ic.RevisionError):
            self.ledger.record_item(_item("jade", 2))
        with self.assertRaises(ic.RevisionError):
            self.ledger.record_item(_item("jade", 3), revision=4)


class ReconcileCompareTest(unittest.TestCase):
    def test_report_classifies_missing_stale_ahead_extra_and_matching(self):
        digest = [
            {"externalId": "matching", "revision": 3, "semanticHash": "a" * 64},
            {"externalId": "missing", "revision": 4, "semanticHash": "b" * 64},
            {"externalId": "stale-old", "revision": 5, "semanticHash": "c" * 64},
            {"externalId": "stale-hash", "revision": 6, "semanticHash": "d" * 64},
            {"externalId": "ahead", "revision": 3, "semanticHash": "e" * 64},
        ]
        platform = [
            {"externalId": "matching", "revision": 3, "semanticHash": "A" * 64},
            {"externalId": "stale-old", "revision": 4, "semanticHash": "c" * 64},
            {"externalId": "stale-hash", "revision": 6, "semanticHash": "f" * 64},
            {"externalId": "ahead", "revision": 4, "semanticHash": "e" * 64},
            {"externalId": "extra", "revision": 2,
             "availability": "available"},
        ]
        report = ic.compare_reconcile(
            digest, platform, site_id=SITE, source="srv-content-platform",
            generated_at="2026-12-21T12:00:00Z")
        self.assertEqual(report["siteId"], SITE)
        self.assertEqual(report["source"], "srv-content-platform")
        self.assertEqual(report["generatedAt"], "2026-12-21T12:00:00Z")
        self.assertEqual(report["counts"], {
            "digestItems": 5, "platformItems": 5, "matching": 1,
            "missing": 1, "stale": 2, "ahead": 1, "extra": 1,
        })
        self.assertEqual(report["missing"], [
            {"externalId": "missing", "revision": 4}])
        self.assertEqual(report["stale"], [
            {"externalId": "stale-old", "digestRevision": 5,
             "platformRevision": 4},
            {"externalId": "stale-hash", "digestRevision": 6,
             "platformRevision": 6},
        ])
        self.assertEqual(report["ahead"], [
            {"externalId": "ahead", "digestRevision": 3,
             "platformRevision": 4}])
        self.assertEqual(report["extra"], [
            {"externalId": "extra", "platformRevision": 2,
             "availability": "available"}])
        self.assertNotIn("platform-stale", [e["externalId"] for e in digest])

    def test_digest_accepts_full_item_and_excludes_media_urls(self):
        item = _item("jade", 7)
        digest = ic.build_reconcile_digest([item])
        self.assertEqual(digest, [{
            "externalId": "jade",
            "revision": 7,
            "semanticHash": ic.semantic_item_hash(item),
        }])
        changed = copy.deepcopy(item)
        changed["media"][0]["url"] = "https://static.casamigo.net/new.webp"
        self.assertEqual(
            ic.build_reconcile_digest([changed])[0]["semanticHash"],
            digest[0]["semanticHash"],
        )
        with self.assertRaises(ic.ValidationError):
            ic.build_reconcile_digest([{
                "externalId": "jade", "revision": 1,
                "semanticHash": "not-hex"}])
        with self.assertRaises(ic.ValidationError):
            ic.build_reconcile_digest([{"externalId": "jade", "revision": 0}])


class ClientTest(unittest.TestCase):
    def _client(self, *, ledger=None, response=None):
        calls = []

        def transport(method, url, headers, body):
            calls.append({
                "method": method, "url": url,
                "headers": dict(headers), "body": body,
            })
            payload = response if response is not None else {"ok": True}
            return 200, {"Content-Type": "application/json"}, json.dumps(
                payload).encode("utf-8")

        client = ic.IngestionClient(
            SITE, TOKEN, transport=transport, ledger=ledger)
        return client, calls

    def test_default_submit_is_dry_run_and_canonically_signed(self):
        response = {"dryRun": True, "siteId": SITE, "items": []}
        client, calls = self._client(response=response)
        result = client.submit(
            [_item()], mode="replace", sent_at="2026-12-21T12:00:00Z")
        self.assertEqual(result, response)
        self.assertEqual(len(calls), 1)
        call = calls[0]
        self.assertEqual(call["method"], "POST")
        self.assertEqual(
            call["url"],
            f"{ic.DEFAULT_API_BASE}/sites/{SITE}/batches?dry_run=true")
        envelope = json.loads(call["body"].decode("utf-8"))
        self.assertEqual(envelope["apiVersion"], 1)
        self.assertEqual(envelope["mode"], "replace")
        self.assertEqual(envelope["sentAt"], "2026-12-21T12:00:00Z")
        self.assertEqual(envelope["items"], [_item()])
        self.assertEqual(call["body"], ic.canonical_bytes(envelope))
        expected_hash = ic.body_hash(envelope)
        self.assertEqual(call["headers"]["X-Ingest-SHA256"], expected_hash)
        self.assertEqual(
            call["headers"]["Authorization"], f"Bearer {TOKEN}")
        self.assertEqual(call["headers"]["Content-Type"], "application/json")

    def test_live_writes_are_refused_in_tests_before_transport(self):
        client, calls = self._client()
        for mode in ("replace", "patch", "backfill"):
            with self.assertRaises(ic.LiveWriteRefused):
                client.submit([_item("jade", 2)], mode=mode, dry_run=False)
            with self.assertRaises(ic.LiveWriteRefused):
                client.prepare([_item("jade", 2)], mode=mode, dry_run=False)
        self.assertEqual(calls, [])

    def test_client_validation_and_reconcile_is_allowed_in_tests(self):
        with self.assertRaises(ic.ValidationError):
            ic.IngestionClient("", TOKEN, transport=lambda *a: None)
        with self.assertRaises(ic.ValidationError):
            ic.IngestionClient(SITE, "", transport=lambda *a: None)
        client, calls = self._client(response={"report": {"counts": {}}})
        report = client.reconcile([
            {"externalId": "jade", "revision": 2, "semanticHash": "a" * 64},
        ], sent_at="2026-12-21T12:00:00Z")
        self.assertEqual(report, {"counts": {}})
        self.assertEqual(len(calls), 1)
        self.assertNotIn("dry_run", calls[0]["url"])
        envelope = json.loads(calls[0]["body"].decode("utf-8"))
        self.assertEqual(envelope["mode"], "reconcile")
        self.assertEqual(envelope["items"], [{
            "externalId": "jade", "revision": 2, "semanticHash": "a" * 64}])
        self.assertEqual(
            calls[0]["headers"]["X-Ingest-SHA256"], ic.body_hash(envelope))

    def test_dry_run_does_not_advance_the_passed_ledger(self):
        conn = sqlite3.connect(":memory:")
        try:
            ledger = ic.RevisionLedger(conn, site_id=SITE)
            client, _calls = self._client(ledger=ledger)
            client.dry_run([_item("jade", 1)])
            self.assertIsNone(ledger.current("jade"))
            self.assertEqual(ledger.next_revision("jade"), 1)
        finally:
            conn.close()

    def test_client_reconcile_uses_attached_ledger_and_validates_report(self):
        conn = sqlite3.connect(":memory:")
        try:
            ledger = ic.RevisionLedger(conn, site_id=SITE)
            item = _item("jade", 1)
            ledger.record_item(item)
            client, calls = self._client(
                ledger=ledger,
                response={"report": {"siteId": SITE, "counts": {}}})
            report = client.reconcile()
            self.assertEqual(report["siteId"], SITE)
            envelope = json.loads(calls[0]["body"].decode("utf-8"))
            self.assertEqual(envelope["items"], [{
                "externalId": "jade",
                "revision": 1,
                "semanticHash": ic.semantic_item_hash(item),
            }])
        finally:
            conn.close()

    def test_batch_limits_refuse_before_transport(self):
        client, calls = self._client()
        too_many = [_item(f"dev-{index}", 1) for index in range(51)]
        with self.assertRaises(ic.BatchLimitError):
            client.dry_run(too_many)
        wide_media = _item("jade", 1)
        wide_media["media"] = [dict(wide_media["media"][0])
                               for _ in range(101)]
        with self.assertRaises(ic.BatchLimitError):
            client.dry_run([wide_media], mode="replace")
        reconcile_with_media = _item("jade", 1)
        with self.assertRaises(ic.BatchLimitError):
            ic.check_batch_limits(
                {"mode": "reconcile", "items": [reconcile_with_media]}, b"{}")
        self.assertEqual(calls, [])

    def test_batch_envelope_validation_and_api_errors(self):
        with self.assertRaises(ic.ValidationError):
            ic.build_batch_envelope([], mode="replace")
        with self.assertRaises(ic.ValidationError):
            ic.build_batch_envelope([_item()], mode="unknown")
        with self.assertRaises(ic.ValidationError):
            ic.build_batch_envelope([_item()], sent_at="2026-12-21 12:00:00")
        bad = _item()
        bad["revision"] = 0
        with self.assertRaises(ic.ValidationError):
            ic.build_batch_envelope([bad])

        def error_transport(method, url, headers, body):
            return 403, {}, json.dumps({
                "code": "source_not_allowed_for_site",
                "message": "not allowed",
            }).encode("utf-8")

        client = ic.IngestionClient(SITE, TOKEN, transport=error_transport)
        with self.assertRaises(ic.IngestionAPIError) as raised:
            client.dry_run([_item()])
        self.assertEqual(raised.exception.status, 403)
        self.assertEqual(raised.exception.code, "source_not_allowed_for_site")

    def test_ledger_site_must_match_named_site(self):
        conn = sqlite3.connect(":memory:")
        try:
            ledger = ic.RevisionLedger(conn, site_id="another-site")
            with self.assertRaises(ic.ValidationError):
                ic.IngestionClient(SITE, TOKEN, ledger=ledger,
                                   transport=lambda *a: None)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()


class ExplainedAdoptClearTest(unittest.TestCase):
    """Owner D2 (2026-12-22): a deliberate null with a reason explains a clear."""

    def test_clear_with_missing_reason_is_acceptable(self):
        from mcp_server.ingestion_client import warnings_acceptable
        missing = [{"field": "facts.sizeM2Min", "reason": "size_m2_not_stated"},
                   {"field": "facts.sizeM2Max", "reason": "size_m2_not_stated"}]
        self.assertTrue(warnings_acceptable(
            ["field_cleared_on_adopt:freshness,size_m2_min,size_m2_max,town"], missing))

    def test_clear_without_reason_is_acceptable(self):
        # Atlas ruling 2026-12-25: a clear on adopt is never a hold.
        from mcp_server.ingestion_client import warnings_acceptable
        self.assertTrue(warnings_acceptable(
            ["field_cleared_on_adopt:size_m2_min"], []))
        self.assertFalse(warnings_acceptable(
            ["field_cleared_on_adopt:size_m2_min", "location_downgrade"], []))

    def test_an_unconfirmed_delivery_status_clear_is_explained(self):
        from mcp_server.ingestion_client import warnings_acceptable
        missing = [{"field": "facts.deliveryStatus",
                    "reason": "planned_date_passed_delivery_unconfirmed"}]
        warning = ["field_cleared_on_adopt:delivery_status,town"]
        self.assertTrue(warnings_acceptable(warning, missing))
        self.assertTrue(warnings_acceptable(warning, []))

    def test_price_sheet_date_needs_both_bounds_missing(self):
        from mcp_server.ingestion_client import warnings_acceptable
        one = [{"field": "facts.price.sheetDateMin", "reason": "no current price list"}]
        both = one + [{"field": "facts.price.sheetDateMax", "reason": "no current price list"}]
        warning = ["field_cleared_on_adopt:price_sheet_date"]
        self.assertTrue(warnings_acceptable(warning, one))
        self.assertTrue(warnings_acceptable(warning, both))

    def test_unknown_column_and_other_warnings_hold(self):
        from mcp_server.ingestion_client import warnings_acceptable
        missing = [{"field": "facts.lat", "reason": "x"}]
        self.assertTrue(warnings_acceptable(["field_cleared_on_adopt:latitude"], missing))
        self.assertFalse(warnings_acceptable(["location_downgrade:exact->place"], missing))
