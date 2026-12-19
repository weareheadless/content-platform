"""Regression coverage for the Delta Perc ingestion and sync path."""

import json
import unittest
import sqlite3
import tempfile
import requests
from types import SimpleNamespace
from unittest.mock import Mock, patch

from intelligence.process_market_data import (
    SQFT_TO_M2,
    _build_mcp_market_record,
    _merge_mcp_price_rows,
    load_mcp_market_records,
    merge_market_records,
    get_unit_price,
    get_unit_size_m2,
    normalize_price,
    process_city_governance,
    run_pipeline,
)
from pipeline.price_updater import Orchestrator
from webflow.webflow_sync import (
    convert_webflow_number,
    get_market_stat_value,
)


class DeltaPercRegressionTests(unittest.TestCase):
    def test_unit_price_uses_lowest_positive_option(self):
        unit = {
            "pricing_options": [
                {"price": "$0"},
                {"price": "$2,100,000"},
                {"price": "$1,950,000"},
            ],
            "price": 3_000_000,
        }

        self.assertEqual(get_unit_price(unit), 1_950_000)

    def test_unit_size_falls_back_from_square_feet(self):
        self.assertEqual(get_unit_size_m2({"total_sqft": 1_000}), 1_000 * SQFT_TO_M2)
        self.assertEqual(get_unit_size_m2({"total_m2": 120, "total_sqft": 1_000}), 120)

    def test_single_listing_size_can_come_from_explicit_m2_narrative(self):
        self.assertEqual(
            get_unit_size_m2(
                {"total_m2": None},
                {"total_units": 1, "typology_details": "Single home with 333.07 m2 total construction."},
            ),
            333.07,
        )

    def test_normalize_price_does_not_divide_by_zero(self):
        self.assertEqual(normalize_price(1_000_000, "MXN", 0), 1_000_000)

    def test_webflow_market_stats_mapping_supports_dict_and_json(self):
        stats = {"primary_category": "Value Opportunity", "delta_pct": -16.7}

        self.assertEqual(get_market_stat_value("Investment Tag", stats), "Value Opportunity")
        self.assertEqual(get_market_stat_value("Delta Perc", stats), -16.7)
        self.assertEqual(get_market_stat_value("Delta Perc", '{"delta_pct": -16.7}'), -16.7)
        self.assertIsNone(get_market_stat_value("Delta Perc", "not-json"))

    def test_delta_number_conversion_preserves_negative_values(self):
        self.assertEqual(convert_webflow_number(-16.7, "Delta Perc"), -16.7)
        self.assertEqual(convert_webflow_number("$1,234.50", "Price"), 1234.5)

    def test_update_webflow_item_recovers_from_stale_id(self):
        import intelligence.process_market_data as market_data

        stale = Mock(status_code=404)
        stale.raise_for_status.side_effect = Exception("stale")
        resolved = Mock(status_code=200)
        resolved.raise_for_status.return_value = None

        with patch.object(market_data.requests, "patch", side_effect=[stale, resolved]) as patch_request, \
             patch.object(market_data, "get_webflow_item_id_by_name", return_value="current-id"):
            result = market_data.update_webflow_item(
                "stale-id",
                -16.7,
                "Value Opportunity",
                {
                    "delta": "delta-perc",
                    "tag": "investment-tag",
                    "tag_options": {"value opportunity": "value-option-id"},
                },
                "Zonna",
            )

        self.assertEqual(result, "current-id")
        self.assertEqual(patch_request.call_count, 2)
        self.assertTrue(patch_request.call_args_list[-1].args[0].endswith("/current-id/live"))
        self.assertEqual(
            patch_request.call_args_list[-1].kwargs["json"],
            {
                "fieldData": {
                    "delta-perc": -16.7,
                    "investment-tag": "value-option-id",
                }
            },
        )

    def test_update_webflow_item_can_clear_delta_without_clearing_tag(self):
        import intelligence.process_market_data as market_data

        response = Mock(status_code=200)
        response.raise_for_status.return_value = None

        with patch.object(market_data.requests, "patch", return_value=response) as patch_request:
            result = market_data.update_webflow_item(
                "namaste-id",
                None,
                None,
                {"delta": "delta-perc", "tag": "investment-tag"},
                "Namaste",
            )

        self.assertEqual(result, "namaste-id")
        self.assertEqual(
            patch_request.call_args.kwargs["json"],
            {"fieldData": {"delta-perc": None}},
        )

    def test_update_webflow_item_maps_legacy_premium_tag_to_prime_option(self):
        import intelligence.process_market_data as market_data

        response = Mock(status_code=200)
        response.raise_for_status.return_value = None

        with patch.object(market_data.requests, "patch", return_value=response) as patch_request:
            result = market_data.update_webflow_item(
                "property-id",
                31.4,
                "Premium Collection",
                {
                    "delta": "delta-perc",
                    "tag": "investment-tag",
                    "tag_options": {"prime collection": "prime-option-id"},
                },
                "Nhoa",
            )

        self.assertEqual(result, "property-id")
        self.assertEqual(
            patch_request.call_args.kwargs["json"],
            {
                "fieldData": {
                    "delta-perc": 31.4,
                    "investment-tag": "prime-option-id",
                }
            },
        )

    def test_update_webflow_item_updates_never_published_items_as_drafts(self):
        import intelligence.process_market_data as market_data

        live_conflict = Mock(status_code=409)
        live_conflict.json.return_value = {
            "message": "Conflict: Live PATCH updates can't be applied to items that have never been published"
        }
        live_conflict.raise_for_status.side_effect = requests.HTTPError("conflict")
        staged = Mock(status_code=200)
        staged.raise_for_status.return_value = None

        with patch.object(
            market_data.requests,
            "patch",
            side_effect=[live_conflict, staged],
        ) as patch_request:
            result = market_data.update_webflow_item(
                "draft-id",
                -1.0,
                "Market Price",
                {
                    "delta": "delta-perc",
                    "tag": "investment-tag",
                    "tag_options": {"market price": "market-option-id"},
                },
                "Amira District",
            )

        self.assertEqual(result, "draft-id")
        self.assertEqual(patch_request.call_count, 2)
        self.assertTrue(patch_request.call_args_list[0].args[0].endswith("/draft-id/live"))
        self.assertTrue(patch_request.call_args_list[1].args[0].endswith("/draft-id"))

    def test_mcp_price_rows_use_only_the_newest_row_never_a_mix(self):
        # Plan §3: no column-by-column mix of several lists. The loader passes
        # the served price; if more than one row is handed over, the newest
        # row stands alone and an older list's types are not carried over.
        merged = _merge_mcp_price_rows([
            {
                "currency": "MXN",
                "price_1_bed": 70_000,
                "price_2_bed": 80_000,
                "size_m2_min": 40,
                "size_m2_max": 80,
                "source_modified_time": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-02T00:00:00Z",
            },
            {
                "currency": "MXN",
                "price_1_bed": 75_000,
                "size_m2_min": 45,
                "size_m2_max": 90,
                "source_modified_time": "2026-02-01T00:00:00Z",
                "updated_at": "2026-02-02T00:00:00Z",
            },
        ])

        self.assertEqual(merged["price_1_bed"], 75_000)
        self.assertNotIn("price_2_bed", merged)
        self.assertEqual(merged["size_m2_min"], 45)
        self.assertEqual(merged["size_m2_max"], 90)

    def test_mcp_record_is_observation_only_and_keeps_verified_webflow_link(self):
        record = _build_mcp_market_record(
            {
                "slug": "ixuh",
                "name": "Ixuh",
                "location": "Playa del Carmen",
                "zone": "Colosio",
                "price_range": "4,200,000 - 6,500,000 MXN",
                "source_health": "healthy",
                "data_state": "current",
            },
            [{
                "currency": "MXN",
                "price_1_bed": 82_930.2,
                "size_m2_min": 46.62,
                "size_m2_max": 95.64,
            }],
            {
                "collection_id": "property-collection",
                "item_id": "property-item",
                "link_state": "verified",
            },
        )

        self.assertIsNotNone(record)
        self.assertTrue(record.payload["_mcp_source"])
        self.assertTrue(record.payload["_market_observation_only"])
        self.assertEqual(record.payload["_webflow_item_id"], "property-item")
        self.assertEqual(record.payload["unit_prices"][0]["bedrooms"], "1 Bed")
        self.assertAlmostEqual(
            record.payload["unit_prices"][0]["price"]
            / record.payload["unit_prices"][0]["total_m2"],
            82_930.2,
            places=2,
        )

    def test_mcp_loader_requires_current_healthy_verified_rows(self):
        with tempfile.NamedTemporaryFile(suffix=".db") as database:
            conn = sqlite3.connect(database.name)
            conn.executescript("""
                CREATE TABLE developments (
                    slug TEXT, name TEXT, location TEXT, zone TEXT,
                    property_type TEXT, price_range TEXT,
                    lifecycle_state TEXT, data_state TEXT
                );
                CREATE TABLE drive_scan_state (
                    dev_slug TEXT, source_health TEXT, last_success_at TEXT
                );
                CREATE TABLE development_drive_mappings (
                    dev_slug TEXT, mapping_state TEXT, folder_kind TEXT,
                    is_current INTEGER
                );
                CREATE TABLE webflow_development_links (
                    dev_slug TEXT, collection_kind TEXT, collection_id TEXT,
                    item_id TEXT, link_state TEXT
                );
                CREATE TABLE price_sqm (
                    dev_slug TEXT, drive_file_id TEXT, currency TEXT,
                    studio REAL, price_1_bed REAL, price_2_bed REAL,
                    price_3_bed REAL, price_4_bed REAL, penthouse REAL,
                    villa REAL, general REAL,
                    size_m2_min REAL, size_m2_max REAL,
                    type_ranges_json TEXT, units_json TEXT,
                    updated_at TEXT
                );
                CREATE TABLE documents (
                    dev_slug TEXT, drive_file_id TEXT, drive_name TEXT,
                    doc_type TEXT, doc_type_override TEXT,
                    created_at TEXT, modified_time TEXT, relevance TEXT
                );
                INSERT INTO developments VALUES
                    ('ixuh', 'Ixuh', 'Playa del Carmen', 'Colosio',
                     'Condo', '4,200,000 - 6,500,000 MXN', 'active', 'current'),
                    ('stale', 'Stale', 'Tulum', 'Region 15', 'Condo',
                     '1,000,000 MXN', 'active', 'frozen');
                INSERT INTO drive_scan_state VALUES
                    ('ixuh', 'healthy', '2026-09-08T00:00:00Z'),
                    ('stale', 'healthy', '2026-09-08T00:00:00Z');
                INSERT INTO development_drive_mappings VALUES
                    ('ixuh', 'verified', 'development_root', 1),
                    ('stale', 'verified', 'development_root', 1);
                INSERT INTO webflow_development_links VALUES
                    ('ixuh', 'property_listings', 'property-collection',
                     'property-item', 'verified');
                INSERT INTO documents VALUES
                    ('ixuh', 'price-file', 'prices.pdf', 'price_list', NULL,
                     '2026-09-01 00:00:00', '2026-09-08T00:00:00Z', NULL);
            """)
            # The served price is read from the repaired reader's envelope.
            envelope = {
                "reader": "text@test", "as_of": "2026-09-08", "scope": None,
                "currency": "MXN", "currency_basis": "printed", "input": "text",
                "discounts": [],
                "types": {"1_bed": {
                    "min_price": 82930.2 * 46.62, "min_price_size_m2": 46.62,
                    "max_price": 82930.2 * 95.64, "max_price_size_m2": 95.64,
                    "size_min_m2": 46.62, "size_max_m2": 95.64,
                    "units_priced": 3}},
            }
            conn.execute(
                "INSERT INTO price_sqm (dev_slug, drive_file_id, currency, "
                "price_1_bed, size_m2_min, size_m2_max, type_ranges_json, "
                "updated_at) VALUES ('ixuh','price-file','MXN',82930.2,46.62,"
                "95.64,?,'2026-09-08T00:00:00Z')", (json.dumps(envelope),))
            # A development whose only stored row has no repaired reading, and
            # one whose document was removed, are served nothing.
            conn.execute(
                "INSERT INTO price_sqm (dev_slug, drive_file_id, currency, "
                "price_1_bed, size_m2_min, size_m2_max, updated_at) VALUES "
                "('stale','gone-file','MXN',50000,40,60,'2026-09-08T00:00:00Z')")
            conn.commit()
            conn.close()

            records = load_mcp_market_records(database.name)

        self.assertEqual([record.id for record in records], ["mcp:ixuh"])
        self.assertEqual(records[0].payload["_webflow_item_id"], "property-item")

    def test_mcp_duplicate_replaces_legacy_record_without_changing_other_records(self):
        legacy_ixuh = SimpleNamespace(
            id="legacy-ixuh", payload={"development_name": "Ixuh"}
        )
        legacy_zonna = SimpleNamespace(
            id="legacy-zonna", payload={"development_name": "Zonna"}
        )
        mcp_ixuh = SimpleNamespace(
            id="mcp:ixuh", payload={"development_name": "Ixuh"}
        )

        merged = merge_market_records(
            [legacy_ixuh, legacy_zonna], [mcp_ixuh]
        )

        self.assertEqual([record.id for record in merged], ["legacy-zonna", "mcp:ixuh"])

    def test_mcp_observation_does_not_write_a_synthetic_qdrant_point(self):
        record = _build_mcp_market_record(
            {
                "slug": "ixuh",
                "name": "Ixuh",
                "location": "Playa del Carmen",
                "zone": "Colosio",
                "price_range": "4,200,000 - 6,500,000 MXN",
            },
            [{"currency": "MXN", "price_1_bed": 82_930.2,
              "size_m2_min": 46.62, "size_m2_max": 95.64}],
        )
        client = Mock()
        client.scroll.return_value = ([], None)

        with patch("intelligence.process_market_data.calculate_trends", return_value={}):
            process_city_governance(
                client, "Playa del Carmen", [record], 16.9332, {},
                target_development_name="Ixuh",
            )

        client.set_payload.assert_not_called()

    def test_mcp_observation_contributes_to_benchmark_but_not_inventory(self):
        record = _build_mcp_market_record(
            {
                "slug": "ixuh",
                "name": "Ixuh",
                "location": "Playa del Carmen",
                "zone": "Colosio",
                "price_range": "4,200,000 - 6,500,000 MXN",
            },
            [{
                "currency": "MXN",
                "price_1_bed": 82_930.2,
                "size_m2_min": 46.62,
                "size_m2_max": 95.64,
            }],
            {
                "collection_id": "property-collection",
                "item_id": "property-item",
                "link_state": "verified",
            },
        )
        client = Mock()

        with patch("intelligence.process_market_data.calculate_trends", return_value={}), \
             patch("intelligence.process_market_data.update_webflow_item", return_value="property-item") as update:
            process_city_governance(
                client, "Playa del Carmen", [record], 16.9332,
                {"delta": "delta-perc", "tag": "investment-tag"},
                target_development_name="Ixuh",
            )

        client.set_payload.assert_not_called()
        update.assert_called_once()
        self.assertEqual(update.call_args.args[0], "property-item")
        self.assertEqual(update.call_args.args[2], "Market Price")
        self.assertEqual(update.call_args.kwargs["collection_id"], "property-collection")

        brief = next(
            call.kwargs["points"][0].payload
            for call in client.upsert.call_args_list
            if call.kwargs["points"][0].payload.get("type") == "city_brief"
        )
        market_stats = brief["market_stats"]
        self.assertAlmostEqual(market_stats["macro"]["city_median_pps"], 4897.49, places=2)
        self.assertEqual(market_stats["macro"]["total_inventory"], 0)
        self.assertEqual(market_stats["asset_classes"]["1 Bed"]["inventory"], 0)

    def test_unlinked_mcp_observation_cannot_fallback_to_webflow_name_match(self):
        record = _build_mcp_market_record(
            {
                "slug": "unlinked-development",
                "name": "Unlinked Development",
                "location": "Playa del Carmen",
                "zone": "Colosio",
                "price_range": "MXN",
            },
            [{
                "currency": "MXN",
                "price_1_bed": 82_930.2,
                "size_m2_min": 46.62,
                "size_m2_max": 95.64,
            }],
            {
                "collection_id": "property-collection",
                "item_id": "property-item",
                "link_state": "ambiguous",
            },
        )
        client = Mock()

        with patch("intelligence.process_market_data.calculate_trends", return_value={}), \
             patch("intelligence.process_market_data.update_webflow_item") as update:
            process_city_governance(
                client, "Playa del Carmen", [record], 16.9332,
                {"delta": "delta-perc", "tag": "investment-tag"},
            )

        update.assert_not_called()

    def test_targeted_pipeline_merges_mcp_without_qdrant_listing_write(self):
        record = _build_mcp_market_record(
            {
                "slug": "ixuh",
                "name": "Ixuh",
                "location": "Playa del Carmen",
                "zone": "Colosio",
                "price_range": "MXN",
            },
            [{
                "currency": "MXN",
                "price_1_bed": 82_930.2,
                "size_m2_min": 46.62,
                "size_m2_max": 95.64,
            }],
            {
                "collection_id": "property-collection",
                "item_id": "property-item",
                "link_state": "verified",
            },
        )
        legacy_duplicate = SimpleNamespace(
            id="legacy-ixuh",
            payload={
                "development_name": "Ixuh",
                "city": "Playa del Carmen",
                "region": "Colosio",
                "unit_prices": [{"bedrooms": 1, "price": 400_000, "total_m2": 60}],
            },
        )
        client = Mock()
        client.scroll.return_value = ([legacy_duplicate], None)

        with patch("intelligence.process_market_data.get_qdrant_client", return_value=client), \
             patch("intelligence.process_market_data.ensure_infrastructure"), \
             patch("intelligence.process_market_data.cleanup_ghost_records") as cleanup, \
             patch(
                 "intelligence.process_market_data.get_webflow_field_slugs",
                 return_value={"delta": "delta-perc", "tag": "investment-tag"},
             ), \
             patch("intelligence.process_market_data.load_mcp_market_records", return_value=[record]), \
             patch("intelligence.process_market_data.calculate_trends", return_value={}), \
             patch("intelligence.process_market_data.update_webflow_item", return_value="property-item") as update:
            run_pipeline("Ixuh")

        cleanup.assert_not_called()
        client.set_payload.assert_not_called()
        update.assert_called_once()
        self.assertEqual(update.call_args.args[0], "property-item")

    def test_listing_delta_prefers_regional_type_benchmark(self):
        target = _build_mcp_market_record(
            {
                "slug": "target-mcp",
                "name": "Target MCP",
                "location": "Playa del Carmen",
                "zone": "Colosio",
                "price_range": "USD",
            },
            [{
                "currency": "USD",
                "price_1_bed": 1_000,
                "size_m2_min": 60,
                "size_m2_max": 60,
            }],
            {
                "collection_id": "property-collection",
                "item_id": "property-item",
                "link_state": "verified",
            },
        )

        def legacy(name, region, pps):
            return SimpleNamespace(
                id=name,
                payload={
                    "development_name": name,
                    "city": "Playa del Carmen",
                    "region": region,
                    "currency": "USD",
                    "unit_prices": [{
                        "bedrooms": 1,
                        "price": pps * 60,
                        "total_m2": 60,
                    }],
                },
            )

        records = [
            target,
            legacy("Colosio Peer", "Colosio", 1_000),
            legacy("Other One", "Aldea", 3_000),
            legacy("Other Two", "Aldea", 3_000),
        ]
        client = Mock()

        with patch("intelligence.process_market_data.calculate_trends", return_value={}), \
             patch("intelligence.process_market_data.update_webflow_item", return_value="property-item") as update:
            process_city_governance(
                client, "Playa del Carmen", records, 1.0,
                {"delta": "delta-perc", "tag": "investment-tag"},
                target_development_name="Target MCP",
            )

        update.assert_called_once()
        self.assertAlmostEqual(update.call_args.args[1], 0.0, places=2)

    def test_pdf_content_type_adds_suffix_to_extensionless_endpoint(self):
        response = Mock(content=b"%PDF-test", headers={"Content-Type": "application/pdf; charset=binary"})
        response.raise_for_status.return_value = None

        with patch("pipeline.price_updater.requests.get", return_value=response):
            content, filename = Orchestrator._download_http_url_bytes(
                object(), "https://static.example.test/doc/price-list"
            )

        self.assertEqual(content, b"%PDF-test")
        self.assertEqual(filename, "price-list.pdf")
