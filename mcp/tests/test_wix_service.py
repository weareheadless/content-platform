# -*- coding: utf-8 -*-
"""Focused tests for the explicit Wix bridge."""
import contextlib
import threading
import time
import unittest
import tempfile
from pathlib import Path
from unittest import mock

from mcp_server import db, wix_service


def setUpModule():
    """These cases exercise the write path, not the publication gate, so they grant
    every fixture development an approved MCP publication. The gate itself is
    covered by ``tests/test_catalog_read_boundary.py``.
    """
    publication = mock.patch.object(
        wix_service.db, "get_latest_publication_revision",
        return_value={"id": 1, "status": "succeeded", "payload": {}},
    )
    publication.start()
    globals()["_PUBLICATION_PATCHER"] = publication


def tearDownModule():
    globals()["_PUBLICATION_PATCHER"].stop()


class WixFieldMappingTest(unittest.TestCase):
    def test_price_field_is_usd_when_source_price_is_mxn(self):
        dev = {
            "slug": "manual-villas", "name": "Villas", "location": "Tulum",
            "status": "Presale", "property_type": "Condo",
        }
        payload = {"structured": {
            "listing_type": "Presale",
            "price_range": "1,000,000 - 2,000,000 MXN",
            "currency": "MXN",
        }}
        with mock.patch.object(
            wix_service.wix_content.currency, "convert",
            side_effect=lambda amount, frm, to: amount / 20,
        ):
            fields = wix_service.build_fields(dev, payload)
        self.assertEqual(
            fields[wix_service.WIX_FIELD_BY_KEY["price"]],
            "$50,000 - $100,000 USD",
        )
        self.assertEqual(
            fields[wix_service.WIX_FIELD_BY_KEY["price_range"]],
            "$50,000 - $100,000 USD",
        )

    def _price_payload(self):
        return {"structured": {
            "listing_type": "Presale",
            "price_range": "1,000,000 - 2,000,000 MXN",
            "currency": "MXN",
        }}

    def test_a_stale_price_is_written_with_its_last_seen_date(self):
        dev = {
            "slug": "manual-villas", "name": "Villas", "location": "Tulum",
            "status": "Presale", "property_type": "Condo",
        }
        stale = {"state": "stale", "as_of": "2025-11-01", "age_days": 397,
                 "price_is_stale": True, "verdict_allowed": False}
        with mock.patch.object(wix_service.freshness_module, "state_for",
                               return_value=stale), \
             mock.patch.object(wix_service.wix_content.currency, "convert",
                               side_effect=lambda amount, frm, to: amount / 20):
            fields = wix_service.build_listings_fields(dev, self._price_payload())
        self.assertIn("priceFrom", fields)
        self.assertEqual(fields["priceFrom"], 50000.0)
        self.assertIn("2025-11-01", fields["notice"])
        self.assertIn("Last seen price", fields["notice"])
        self.assertFalse(fields.get("priceOnRequest"))

    def test_an_expired_listing_asserts_no_price(self):
        dev = {
            "slug": "manual-villas", "name": "Villas", "location": "Tulum",
            "status": "Presale", "property_type": "Condo",
        }
        expired = {"state": "expired", "as_of": None, "verdict_allowed": False}
        with mock.patch.object(wix_service.freshness_module, "state_for",
                               return_value=expired), \
             mock.patch.object(wix_service.wix_content.currency, "convert",
                               side_effect=lambda amount, frm, to: amount / 20):
            fields = wix_service.build_listings_fields(dev, self._price_payload())
        self.assertNotIn("priceFrom", fields)
        self.assertTrue(fields.get("priceOnRequest"))

    def test_build_fields_never_adds_investment_analysis(self):
        dev = {
            "slug": "manual-villas", "name": "Villas", "location": "Tulum",
            "status": "Presale", "property_type": "Condo",
        }
        payload = {
            "development": {"summary": "Source-backed facts"},
            "structured": {
                "listing_type": "Presale",
                "price_range": "$250,000",
                "operating_costs": [{
                    "type": "hoa", "amount": 100, "currency": "USD",
                    "period": "month", "source_quote": "HOA $100 per month",
                }],
                "investment_metrics": [{
                    "metric": "roi", "value": "8%", "source_quote": "ROI 8%",
                }],
            },
        }
        fields = wix_service.build_fields(
            dev, payload,
            generated_content={"amenities_html": "<h2>Amenities</h2><ul><li>Pool</li></ul>"},
        )
        amenities = fields[wix_service.WIX_FIELD_BY_KEY["amenities_html"]].casefold()
        self.assertNotIn("roi", amenities)
        self.assertNotIn("investment analysis", amenities)
        self.assertNotIn("source-reported", amenities)

    def test_failed_wix_media_import_is_rejected(self):
        with mock.patch.object(wix_service, "_request", return_value={"file": {
            "id": "bad-file.jpg", "operationStatus": "FAILED", "sizeInBytes": "-1",
        }}):
            with self.assertRaises(wix_service.WixSyncError):
                wix_service._wait_for_wix_media(
                    "bad-file.jpg", {"Authorization": "test"},
                )

    def test_media_url_prefers_a_fresh_local_signature(self):
        with mock.patch.object(
            wix_service.links, "make_document_url",
            return_value="https://static.example/fresh?exp=9999999999",
        ):
            self.assertEqual(
                wix_service._fresh_media_url(
                    {"url": "https://static.example/stale?exp=1"},
                    {"local_path": "/storage/photo.webp"},
                ),
                "https://static.example/fresh?exp=9999999999",
            )
        self.assertEqual(
            wix_service._fresh_media_url(
                {"url": "https://static.example/stale?exp=1"}, None,
            ),
            "",
        )

    def test_destination_schema_is_taken_from_original_writer(self):
        legacy = wix_service.wix_content._legacy_writer_module()
        self.assertEqual(
            wix_service.WIX_FIELD_BY_KEY["seo_title"],
            legacy.FIELD_MAPPING["title_seo"],
        )
        self.assertEqual(
            wix_service.WIX_FIELD_BY_KEY["amenities_html"],
            legacy.FIELD_MAPPING["amenities_html"],
        )

    def test_build_fields_uses_only_known_facts_and_escapes_html(self):
        dev = {
            "slug": "manual-villas",
            "name": "Villas <Tulum>",
            "location": "Tulum",
            "zone": "Region 15",
            "property_type": "Villa",
            "status": "Presale",
            "gmaps_lat": 20.2,
            "gmaps_lng": -87.4,
            "gmaps_formatted_address": "Tulum, Mexico",
        }
        payload = {
            "development": {"summary": "Source-backed summary"},
            "structured": {
                "description": "A factual <summary>",
                "price_range": "$250,000–$400,000 USD",
                "unit_types": "1 Bedroom, 2 Bedrooms",
                "amenities": ["Pool", "Yoga deck"],
            },
            "gallery": [],
        }

        with mock.patch.object(wix_service.db, "get_documents", return_value=[]):
            fields = wix_service.build_fields(dev, payload)

        self.assertEqual(fields["title"], "Villas <Tulum>")
        self.assertEqual(fields["price"], "$250,000–$400,000 USD")
        self.assertEqual(fields["bed"], "1-2")
        self.assertIsNone(fields["bath"])
        self.assertEqual(fields["type"], "Presale")
        self.assertEqual(fields["housingType"], ["Villa"])
        self.assertIn("&lt;Tulum&gt;", fields["title1"])
        self.assertIn("&lt;summary&gt;", fields["introduction2"])
        self.assertEqual(fields["shortDescription1"], fields["metaDescription"])
        self.assertIn("<li>Pool</li>", fields["introduction22"])
        self.assertEqual(fields["link-recipes-title"], "/real-estate-listings/villas-tulum---tulum")

    def test_a_brochure_is_a_signed_link_and_never_a_public_copy(self):
        """The brochure is a lead magnet, so its URL must expire.

        A permanent static copy under a public directory is not a lead magnet: it
        can be forwarded, it never expires, and nothing ties it to the submission
        that earned it. The link now comes from the store's own signer.
        """
        dev = {"slug": "manual-villas", "name": "Manual Villas", "location": "Tulum"}
        payload = {
            "documents": {"primary": [{"name": "Brochure.pdf"}], "secondary": []},
            "structured": {},
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            local = Path(temp_dir) / "source.pdf"
            local.write_bytes(b"source pdf")
            public_dir = Path(temp_dir) / "public"
            document = {"drive_name": "Brochure.pdf", "local_path": str(local),
                        "doc_type": "brochure", "publicly_shareable": 1}
            with mock.patch.object(wix_service.db, "get_documents", return_value=[document]), \
                 mock.patch.object(wix_service.config, "WIRE_DOC_DIR", public_dir), \
                 mock.patch.object(wix_service.links, "make_document_url",
                                   return_value="https://cdn.example/mcp/x.pdf?md5=s&exp=1"):
                fields = wix_service.build_fields(dev, payload)
            self.assertFalse(public_dir.exists(), "no copy may be staged for publication")
            self.assertIn("Brochure", fields["introduction22"])
            self.assertIn("exp=1", fields["introduction22"])

    def test_a_price_list_or_developer_profile_is_never_linked(self):
        """Their facts are extracted; the file itself carries a legal clause.

        NAMAS Tulum's price list says "all the information is confidential,
        distribution prohibited", and a CV is the developer's own material.
        """
        dev = {"slug": "namas", "name": "Namas", "location": "Tulum"}
        payload = {"documents": {"primary": [{"name": "Prices.pdf"},
                                             {"name": "CV.pdf"}], "secondary": []},
                   "structured": {}}
        with tempfile.TemporaryDirectory() as temp_dir:
            docs = []
            for name, kind in (("Prices.pdf", "price_list"), ("CV.pdf", "developer_profile")):
                local = Path(temp_dir) / name
                local.write_bytes(b"pdf")
                docs.append({"drive_name": name, "local_path": str(local),
                             "doc_type": kind, "publicly_shareable": 1})
            with mock.patch.object(wix_service.db, "get_documents", return_value=docs), \
                 mock.patch.object(wix_service.links, "make_document_url",
                                   return_value="https://cdn.example/x.pdf?exp=1"):
                fields = wix_service.build_fields(dev, payload)
        body = fields.get("introduction22") or ""
        self.assertNotIn("Prices.pdf", body)
        self.assertNotIn("CV.pdf", body)

    def test_a_brochure_without_a_signer_is_omitted_rather_than_exposed(self):
        dev = {"slug": "manual-villas", "name": "Manual Villas", "location": "Tulum"}
        payload = {"documents": {"primary": [{"name": "Brochure.pdf"}]}, "structured": {}}
        with tempfile.TemporaryDirectory() as temp_dir:
            local = Path(temp_dir) / "source.pdf"
            local.write_bytes(b"source pdf")
            document = {"drive_name": "Brochure.pdf", "local_path": str(local),
                        "doc_type": "brochure", "publicly_shareable": 1}
            with mock.patch.object(wix_service.db, "get_documents", return_value=[document]), \
                 mock.patch.object(wix_service.links, "make_document_url",
                                   return_value=str(local)):
                fields = wix_service.build_fields(dev, payload)
        self.assertNotIn("Brochure", fields.get("introduction22") or "")

    def test_wix_legacy_bed_bath_and_meta_fields_are_populated(self):
        dev = {"slug": "magia-102g", "name": "Magia 102G", "location": "Playa del Carmen"}
        payload = {
            "development": {},
            "structured": {
                "description": "A 118 m² apartment with 2 bathrooms.",
                "unit_types": "2 Bedrooms (convertible to 3)",
            },
        }
        with mock.patch.object(wix_service.db, "get_documents", return_value=[]):
            fields = wix_service.build_fields(dev, payload)
        self.assertEqual(fields["bed"], "2-3")
        self.assertEqual(fields["bath"], "2")
        self.assertEqual(fields[wix_service.WIX_FIELD_BY_KEY["listing_type"]], "Presale")
        self.assertEqual(fields["shortDescription1"], fields["metaDescription"])

    def test_wix_defaults_an_unclassified_listing_to_presale(self):
        dev = {
            "slug": "unknown-type", "name": "Unknown Type", "location": "Tulum",
            "status": "Active",
        }
        with mock.patch.object(wix_service.db, "get_documents", return_value=[]):
            fields = wix_service.build_fields(dev, {"structured": {"description": "Source facts."}})
        self.assertEqual(fields[wix_service.WIX_FIELD_BY_KEY["listing_type"]], "Presale")

    def test_media_uri_uses_wix_media_metadata(self):
        uri = wix_service._image_uri(
            {"id": "file-id.jpg", "media": {"width": 800, "height": 600}},
            "manual-villas-1",
        )
        self.assertEqual(
            uri,
            "wix:image://v1/file-id.jpg/manual-villas-1.jpg#originWidth=800&originHeight=600",
        )

    def test_legacy_generated_content_overrides_shallow_fallback_fields(self):
        dev = {"slug": "magia-102g", "name": "Magia 102G", "location": "Playa del Carmen"}
        payload = {"structured": {"description": "factual source summary"}}
        generated = {
            "seo_title": "Magia 102G | 2-Bed Condo in Playa del Carmen",
            "meta_description": "118 m² condo with 2 bedrooms, convertible to 3, in Playa del Carmen.",
            "intro_html": '<div style="text-align: center;"><h2>Magia 102G</h2><p>Intro</p></div>',
            "description_html": '<h2 style="margin-bottom: 16px;">Location and design</h2><p>Detailed facts</p>',
            "amenities_html": '<h2 style="margin-bottom: 16px;">Turnkey Amenities</h2><ul><li>🏊 <strong>Wellness:</strong> Pool</li></ul>',
        }
        with mock.patch.object(wix_service.db, "get_documents", return_value=[]):
            fields = wix_service.build_fields(dev, payload, generated_content=generated)
        self.assertEqual(fields["title2"], generated["seo_title"])
        self.assertEqual(fields["shortDescription"], generated["intro_html"])
        self.assertEqual(fields["shortDescription1"], generated["meta_description"])
        self.assertEqual(fields["metaDescription"], generated["meta_description"])
        self.assertEqual(fields["introduction2"], generated["description_html"])
        self.assertIn("Wellness", fields["introduction22"])

    def test_hyphenated_bedroom_typology_uses_typed_fallback(self):
        dev = {"slug": "villa", "name": "Villa", "location": "Playa del Carmen",
               "property_type": "Villa", "status": "Resale"}
        payload = {"structured": {
            "description": "A 5-bedroom villa with 5 bathrooms.",
            "unit_types": "5-Bedroom Villa",
            "bedrooms_min": 5, "bedrooms_max": 5,
            "size_m2_min": 360, "size_m2_max": 360,
        }}
        with mock.patch.object(wix_service.db, "get_documents", return_value=[]):
            fields = wix_service.build_fields(dev, payload)
        self.assertEqual(fields["bed"], "5")

    def test_typed_owner_dimensions_override_old_typologies_in_wix_fields_and_copy(self):
        dev = {"slug": "playacar", "name": "Playacar Villa",
               "location": "Playa del Carmen", "property_type": "Villa"}
        payload = {"structured": {
            "description": "Old brochure says 360 m² built and 5 bathrooms.",
            "unit_types": "1 Bedroom, 2 Bedrooms",
            "size_m2_min": 350, "size_m2_max": 350,
            "lot_area_m2_min": 500, "lot_area_m2_max": 500,
            "bedrooms_min": 5, "bedrooms_max": 5,
            "bathrooms": 4.5, "garage_spaces": 4,
        }}
        with mock.patch.object(wix_service.db, "get_documents", return_value=[]):
            fields = wix_service.build_fields(dev, payload)

        self.assertEqual(fields["bed"], "5")
        self.assertEqual(fields["bath"], "4.5")
        self.assertIn("350 m²", fields["metaDescription"])
        self.assertNotIn("350 m² built", fields["metaDescription"])
        self.assertIn("500 m² lot", fields["metaDescription"])
        html = fields["introduction22"]
        self.assertIn("Area:</strong> 350 m²", html)
        self.assertIn("Lot Area:</strong> 500 m²", html)
        self.assertIn("Bathrooms:</strong> 4.5", html)
        self.assertNotIn("360 m²", html)
        self.assertNotIn("5 bathrooms", html)

    def test_wix_does_not_fill_missing_bathroom_from_a_generic_default(self):
        dev = {"slug": "unknown-baths", "name": "Unknown Baths", "location": "Tulum"}
        payload = {"structured": {"description": "A source with no bathroom count."}}
        with mock.patch.object(wix_service.db, "get_documents", return_value=[]):
            fields = wix_service.build_fields(dev, payload)
        self.assertIsNone(fields["bath"])
        self.assertIsNone(fields["bed"])

    def test_rental_fields_use_a_distinct_type_title_and_url_slug(self):
        dev = {"slug": "green-home", "name": "Green Home", "location": "Tulum",
               "property_type": "Condo", "status": "Rental"}
        payload = {"development": {"status": "Rental", "price_range": "USD 350,000"},
                   "structured": {"listing_type": "Rental", "price_range": None,
                                  "rental_price": {"status": "found", "amount": 25000,
                                                   "currency": "MXN", "period": "month"}}}
        with mock.patch.object(wix_service.db, "get_documents", return_value=[]):
            fields = wix_service.build_fields(dev, payload, generated_content={
                "seo_title": "Green Home Rental", "meta_description": "Monthly rent",
                "intro_html": "<p>For rent</p>", "description_html": "<p>Rental details</p>",
                "amenities_html": "<p>Monthly rent</p>",
            })
        self.assertEqual(fields["type"], "Rental")
        self.assertEqual(fields["price"], "25,000 MXN")
        self.assertEqual(fields["priceRange"], "25,000 MXN")
        self.assertEqual(fields["title12"], "Green Home for Rent")
        self.assertEqual(fields["link-recipes-title"], "/real-estate-listings/green-home---tulum-rental")

    def test_multiple_remote_title_matches_are_blocked_unless_long_title_disambiguates(self):
        items = [
            {"id": "a", "data": {"title": "Same name", "title12": "Same name - Tulum"}},
            {"id": "b", "data": {"title": "Same name", "title12": "Same name - Cancun"}},
        ]
        dev = {"name": "Same name", "location": "Tulum"}
        self.assertEqual(wix_service._select_candidate(items, dev)["id"], "a")
        with self.assertRaisesRegex(wix_service.WixSyncError, "multiple Wix items"):
            wix_service._select_candidate(items, {"name": "Same name", "location": "Bacalar"})
        with self.assertRaisesRegex(wix_service.WixSyncError, "location cannot be safely matched"):
            wix_service._select_candidate(
                [{"id": "wrong-city", "data": {"title": "Same name", "location": "Cancun"}}],
                {"name": "Same name", "location": "Tulum"},
            )


class WixSyncWorkflowTest(unittest.TestCase):
    def setUp(self):
        # These cases assert the Editor collection's two-gallery contract
        # (`mediagallery`, `mediaGalleryBottom`). That mapping still exists as
        # `build_fields`, but the configured listing target is the Headless
        # project, whose collection holds one gallery. Pin the target here so the
        # legacy contract keeps its coverage instead of silently testing the new
        # one.
        patcher = mock.patch.object(wix_service.config, "WIX_HEADLESS_ENABLED", False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_unit_media_folder_uses_existing_parent_project_name(self):
        dev = {"slug": "aak-g01", "name": "AAK G01"}
        with mock.patch.object(
            wix_service.db, "get_development", return_value={"slug": "aak", "name": "AAK"},
        ) as get_dev:
            folder_name = wix_service._wix_media_folder_name(dev)

        self.assertEqual(folder_name, "AAK")
        get_dev.assert_called_once_with("aak")

    def test_media_folder_is_created_under_root_when_absent(self):
        dev = {"slug": "aak-g01", "name": "AAK G01"}
        with mock.patch.object(
            wix_service.db, "get_development", return_value={"slug": "aak", "name": "AAK"},
        ), mock.patch.object(wix_service, "_request", side_effect=[
            {"folders": []},
            {"folder": {"id": "aak-folder-id", "displayName": "AAK",
                        "parentFolderId": "media-root"}},
        ]) as request:
            folder_id = wix_service._ensure_wix_media_folder(dev, {"Authorization": "test"})

        self.assertEqual(folder_id, "aak-folder-id")
        self.assertTrue(request.call_args_list[0].args[1].endswith("/folders/search"))
        self.assertEqual(
            request.call_args_list[1].kwargs["json"],
            {"displayName": "AAK", "parentFolderId": "media-root"},
        )

    def test_media_folder_creation_is_serialized_across_threads(self):
        """Two syncs that both see no folder must create exactly one.

        Petrus (2026-12-04) got two root folders four seconds apart, then every
        later sync refused them. The catalog row lock makes search+create one
        critical section, so the second thread waits and then finds the first
        thread's folder instead of creating its own.
        """
        dev = {"slug": "petrus", "name": "Petrus"}
        headers = {"Authorization": "test"}
        guard = threading.Lock()
        folders: list[dict] = []
        counts = {"search": 0, "create": 0}

        def fake_request(method, url, *, headers, **kwargs):
            if url.endswith("/folders/search"):
                with guard:
                    counts["search"] += 1
                # Both threads would reach this before either creates if the
                # lock were absent; that is the race being guarded.
                time.sleep(0.1)
                with guard:
                    return {"folders": [dict(folder) for folder in folders]}
            time.sleep(0.05)
            folder = {
                "id": "petrus-folder-id", "displayName": "Petrus",
                "parentFolderId": "media-root",
                "createdDate": "2026-12-07T10:00:00Z",
            }
            with guard:
                counts["create"] += 1
                folders.append(folder)
            return {"folder": folder}

        barrier = threading.Barrier(2)
        results: list[str] = []
        errors: list[BaseException] = []

        def worker():
            barrier.wait()
            try:
                results.append(wix_service._ensure_wix_media_folder(dev, headers))
            except BaseException as exc:  # pragma: no cover - surfaced below
                errors.append(exc)
            finally:
                db.close_conn()

        with mock.patch.object(wix_service, "_request", side_effect=fake_request):
            threads = [threading.Thread(target=worker) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)

        self.assertEqual(errors, [])
        self.assertEqual(results, ["petrus-folder-id", "petrus-folder-id"])
        self.assertEqual(counts["create"], 1)
        self.assertEqual(len(folders), 1)

    def test_media_folder_lock_is_released_after_an_exception(self):
        dev = {"slug": "petrus", "name": "Petrus"}

        def failing_request(method, url, *, headers, **kwargs):
            if url.endswith("/folders/search"):
                return {"folders": []}
            raise wix_service.WixSyncError("Wix could not create the folder")

        with mock.patch.object(wix_service, "_request", side_effect=failing_request):
            with self.assertRaises(wix_service.WixSyncError):
                wix_service._ensure_wix_media_folder(dev, {"Authorization": "t"})

        # A zero wait only succeeds if the failed attempt released its row.
        with db.media_folder_lock(
            wix_service.config.WIX_LISTINGS_SITE_ID, "Petrus", wait_seconds=0,
        ):
            pass

    def test_duplicate_media_folders_prefer_the_folder_with_cached_files(self):
        matches = [
            self._media_folder("folder-big", "2026-12-04T22:00:18Z"),
            self._media_folder("folder-cached", "2026-12-04T22:00:22Z"),
        ]
        inventories = {
            "folder-big": [{"id": f"other-{index}"} for index in range(5)],
            "folder-cached": [{"id": "cached-file"}, {"id": "other-file"}],
        }

        def fake_request(method, url, *, headers, **kwargs):
            return {"files": inventories[kwargs["params"]["parentFolderId"]]}

        with mock.patch.object(wix_service, "_request", side_effect=fake_request), \
             self.assertLogs("mcp_server.wix_service", level="WARNING") as logs:
            chosen = wix_service._resolve_duplicate_media_folders(
                matches, {"Authorization": "t"},
                folder_name="Petrus", cached_file_ids={"cached-file"},
            )

        self.assertEqual(chosen["id"], "folder-cached")
        message = "\n".join(logs.output)
        self.assertIn("folder-big", message)
        self.assertIn("folder-cached", message)

    def test_duplicate_media_folders_fall_back_to_most_files_then_oldest(self):
        matches = [
            self._media_folder("folder-small", "2026-01-01T00:00:00Z"),
            self._media_folder("folder-big-new", "2026-03-01T00:00:00Z"),
            self._media_folder("folder-big-old", "2026-02-01T00:00:00Z"),
        ]
        inventories = {
            "folder-small": [{"id": "small-1"}],
            "folder-big-new": [{"id": f"new-{index}"} for index in range(5)],
            "folder-big-old": [{"id": f"old-{index}"} for index in range(5)],
        }

        def fake_request(method, url, *, headers, **kwargs):
            return {"files": inventories[kwargs["params"]["parentFolderId"]]}

        with mock.patch.object(wix_service, "_request", side_effect=fake_request), \
             self.assertLogs("mcp_server.wix_service", level="WARNING") as logs:
            chosen = wix_service._resolve_duplicate_media_folders(
                matches, {"Authorization": "t"}, folder_name="Petrus",
            )

        self.assertEqual(chosen["id"], "folder-big-old")
        message = "\n".join(logs.output)
        for folder_id in inventories:
            self.assertIn(folder_id, message)

    def test_duplicate_media_folders_raise_only_when_indistinguishable(self):
        matches = [
            self._media_folder("folder-a", "2026-12-04T22:00:18Z"),
            self._media_folder("folder-b", "2026-12-04T22:00:18Z"),
        ]
        inventories = {
            "folder-a": [{"id": f"a-{index}"} for index in range(3)],
            "folder-b": [{"id": f"b-{index}"} for index in range(3)],
        }

        def fake_request(method, url, *, headers, **kwargs):
            return {"files": inventories[kwargs["params"]["parentFolderId"]]}

        with mock.patch.object(wix_service, "_request", side_effect=fake_request), \
             self.assertLogs("mcp_server.wix_service", level="WARNING") as logs, \
             self.assertRaises(wix_service.WixSyncError):
            wix_service._resolve_duplicate_media_folders(
                matches, {"Authorization": "t"}, folder_name="Petrus",
            )

        message = "\n".join(logs.output)
        self.assertIn("folder-a", message)
        self.assertIn("folder-b", message)

    def test_media_folder_with_duplicates_is_resolved_instead_of_refused(self):
        dev = {"slug": "duplicate-resolution-dev", "name": "Petrus"}
        matches = [
            self._media_folder("folder-old", "2026-12-04T22:00:18Z"),
            self._media_folder("folder-new", "2026-12-04T22:00:22Z"),
        ]
        inventories = {
            "folder-old": [{"id": "old-1"}],
            "folder-new": [{"id": "new-1"}, {"id": "new-2"}],
        }

        def fake_request(method, url, *, headers, **kwargs):
            if url.endswith("/folders/search"):
                return {"folders": matches}
            if url.endswith("/site-media/v1/files"):
                return {"files": inventories[kwargs["params"]["parentFolderId"]]}
            raise AssertionError(f"unexpected Wix write: {url}")

        with mock.patch.object(wix_service, "_request", side_effect=fake_request), \
             self.assertLogs("mcp_server.wix_service", level="WARNING"):
            folder_id = wix_service._ensure_wix_media_folder(
                dev, {"Authorization": "t"},
            )

        self.assertEqual(folder_id, "folder-new")

    @staticmethod
    def _media_folder(folder_id, created):
        return {
            "id": folder_id, "displayName": "Petrus",
            "parentFolderId": "media-root", "createdDate": created,
        }

    def test_cached_media_is_moved_to_project_folder_with_update_file_descriptor(self):
        headers = {"Authorization": "test"}
        original = {"id": "wix-file-id", "parentFolderId": "media-root", "displayName": "Photo"}
        with mock.patch.object(wix_service, "_request", return_value={
            "file": {"id": "wix-file-id", "parentFolderId": "aak-folder-id"},
        }) as request:
            updated = wix_service._move_wix_media_file(original, "aak-folder-id", headers)

        self.assertEqual(updated["parentFolderId"], "aak-folder-id")
        self.assertTrue(request.call_args.args[1].endswith("/files/update-file-descriptor"))
        self.assertEqual(request.call_args.kwargs["json"]["fieldMask"], "parentFolderId")

    def test_all_cached_project_media_is_moved_even_if_not_in_current_gallery(self):
        cached = [{
            "source_key": f"drive-{index}",
            "wix_image_uri": f"wix:image://file-{index}",
            "file": {"id": f"file-{index}", "parentFolderId": "media-root"},
        } for index in range(2)]
        with mock.patch.object(wix_service.db, "list_wix_media_cache", return_value=cached), \
             mock.patch.object(wix_service.db, "save_wix_media_cache") as save_cache, \
             mock.patch.object(wix_service, "_request", side_effect=[
                 {"file": {"id": "file-0", "parentFolderId": "aak-folder-id"}},
                 {"file": {"id": "file-1", "parentFolderId": "aak-folder-id"}},
             ]) as request:
            moved = wix_service._move_cached_project_media(
                "aak-g01", "aak-folder-id", {"Authorization": "test"},
            )

        self.assertEqual(moved, 2)
        self.assertEqual(request.call_count, 2)
        self.assertEqual(save_cache.call_count, 2)

    def test_new_gallery_media_imports_directly_to_project_folder_and_keeps_alt_description(self):
        dev = {"slug": "aak-g01", "name": "AAK G01"}
        payload = {"gallery": [{
            "name": "IMG_1.jpg", "url": "https://static.example/img-1.jpg",
            "caption": "Furnished living room",
        }]}
        document = {"drive_name": "IMG_1.jpg", "drive_file_id": "drive-file-1",
                    "local_path": "/storage/IMG_1.webp"}
        def fake_request(method, url, **kwargs):
            file_data = {
                "id": "wix-file-1.jpg", "url": "https://static.wixstatic.com/media/file.jpg",
                "displayName": "Furnished living room", "parentFolderId": "aak-folder-id",
                "media": {"width": 1200, "height": 800},
                "operationStatus": "READY", "sizeInBytes": 1234,
            }
            if url.endswith("/site-media/v1/files/import"):
                return {"file": {**file_data, "operationStatus": "PENDING"}}
            if "/site-media/v1/files/" in url:
                return {"file": file_data}
            raise AssertionError(url)

        with mock.patch.object(wix_service, "_ensure_wix_media_folder",
                               return_value="aak-folder-id"), \
             mock.patch.object(wix_service.db, "list_wix_media_cache", return_value=[]), \
             mock.patch.object(wix_service.db, "get_documents", return_value=[document]), \
             mock.patch.object(wix_service.db, "get_wix_media_cache", return_value=None), \
             mock.patch.object(wix_service.db, "save_wix_media_cache") as save_cache, \
             mock.patch.object(wix_service, "_request", side_effect=fake_request) as request:
            result = wix_service._gallery_items(dev, payload, {"Authorization": "test"})

        import_call = next(
            call for call in request.call_args_list
            if call.args[1].endswith("/site-media/v1/files/import")
        )
        self.assertEqual(import_call.kwargs["json"]["parentFolderId"], "aak-folder-id")
        self.assertEqual(result[0]["title"], "")
        self.assertEqual(result[0]["description"], "Furnished living room")
        self.assertEqual(result[0]["alt"], "Furnished living room")
        save_cache.assert_called_once()

    def test_one_failed_photo_does_not_block_the_rest_of_the_gallery(self):
        """A listing with nine good images is publishable.

        Measured 2026-12-03: `bojo-luxury` failed the whole sync because Wix could
        not import one photo, although the file served 200 from the asset origin.
        A gallery is a selection — refusing the listing leaves the page worse than
        a partial gallery, and the failure is reported instead of hidden.
        """
        dev = {"slug": "bojo", "name": "Bojo"}
        payload = {"gallery": [
            {"name": "good-1.jpg", "url": "https://static.example/1.jpg", "caption": "One"},
            {"name": "bad.jpg", "url": "https://static.example/bad.jpg", "caption": "Bad"},
            {"name": "good-2.jpg", "url": "https://static.example/2.jpg", "caption": "Two"},
        ]}
        documents = [
            {"drive_name": "good-1.jpg", "drive_file_id": "d1", "local_path": "/s/1.webp"},
            {"drive_name": "bad.jpg", "drive_file_id": "d2", "local_path": "/s/bad.webp"},
            {"drive_name": "good-2.jpg", "drive_file_id": "d3", "local_path": "/s/2.webp"},
        ]

        def import_media(url, alt, folder_id, headers, *, attempts=3):
            if "bad" in url:
                raise wix_service.WixSyncError("Wix could not import listing photo")
            return {"id": f"file-{alt}", "url": "https://static.wixstatic.com/media/x.jpg",
                    "displayName": alt, "parentFolderId": folder_id,
                    "media": {"width": 10, "height": 10},
                    "operationStatus": "READY", "sizeInBytes": 1}

        with mock.patch.object(wix_service, "_ensure_wix_media_folder", return_value="f"), \
             mock.patch.object(wix_service.db, "list_wix_media_cache", return_value=[]), \
             mock.patch.object(wix_service.db, "get_documents", return_value=documents), \
             mock.patch.object(wix_service.db, "get_wix_media_cache", return_value=None), \
             mock.patch.object(wix_service.db, "save_wix_media_cache"), \
             mock.patch.object(wix_service, "_import_wix_media", side_effect=import_media):
            result = wix_service._gallery_items(dev, payload, {"Authorization": "t"})

        self.assertEqual(len(result), 2)
        self.assertEqual([item["alt"] for item in result], ["One", "Two"])

    def test_cached_gallery_media_is_moved_and_cache_kept_in_project_folder(self):
        dev = {"slug": "aak-g01", "name": "AAK G01"}
        payload = {"gallery": [{
            "name": "IMG_1.jpg", "url": "https://static.example/img-1.jpg",
            "caption": "Furnished living room",
        }]}
        document = {"drive_name": "IMG_1.jpg", "drive_file_id": "drive-file-1",
                    "local_path": "/storage/IMG_1.webp"}
        cached_file = {"id": "wix-file-1.jpg", "parentFolderId": "media-root"}
        def fake_request(method, url, **kwargs):
            file_data = {
                "id": "wix-file-1.jpg", "parentFolderId": "aak-folder-id",
                "url": "https://static.wixstatic.com/media/file.jpg",
                "operationStatus": "READY", "sizeInBytes": 1234,
            }
            if url.endswith("/files/update-file-descriptor"):
                return {"file": file_data}
            if "/site-media/v1/files/" in url:
                return {"file": {**file_data, "parentFolderId": "media-root"}}
            raise AssertionError(url)

        with mock.patch.object(wix_service, "_ensure_wix_media_folder",
                               return_value="aak-folder-id"), \
             mock.patch.object(wix_service.db, "list_wix_media_cache", return_value=[]), \
             mock.patch.object(wix_service.db, "get_documents", return_value=[document]), \
             mock.patch.object(wix_service.db, "get_wix_media_cache", return_value={
                 "wix_image_uri": "wix:image://v1/wix-file-1.jpg/aak-g01-1.webp",
                 "file": cached_file,
             }), \
             mock.patch.object(wix_service.db, "save_wix_media_cache") as save_cache, \
             mock.patch.object(wix_service, "_request", side_effect=fake_request) as request:
            result = wix_service._gallery_items(dev, payload, {"Authorization": "test"})

        self.assertTrue(request.call_args.args[1].endswith("/files/update-file-descriptor"))
        self.assertEqual(request.call_args.kwargs["json"]["file"]["parentFolderId"],
                         "aak-folder-id")
        self.assertEqual(result[0]["title"], "")
        self.assertEqual(result[0]["description"], "Furnished living room")
        save_cache.assert_called_once()
        self.assertEqual(save_cache.call_args.kwargs["file_data"]["parentFolderId"],
                         "aak-folder-id")

    def test_wix_sync_reserves_final_three_selected_photos_for_bottom_gallery(self):
        dev = {
            "slug": "gallery-rental", "name": "Gallery Listing", "location": "Tulum",
            "status": "Rental", "property_type": "Condo",
            "lifecycle_state": "active", "data_state": "current",
        }
        for image_count, expected_top in ((10, 7), (13, 10), (30, 27)):
            with self.subTest(image_count=image_count):
                payload = {
                    "development": {"status": "Rental", "property_type": "Condo"},
                    "structured": {
                        "listing_type": "Rental", "rental_price": {
                            "status": "found", "amount": 25000, "currency": "MXN",
                            "period": "month",
                        },
                    },
                    "gallery": [{"name": f"photo-{index}.jpg", "caption": f"Photo {index}"}
                                for index in range(image_count)],
                    "documents": {"primary": [], "secondary": []},
                }
                gallery_items = [{
                    "type": "image", "src": f"wix:image://photo-{index}", "title": "",
                    "description": f"Photo {index}", "alt": f"Photo {index}",
                } for index in range(image_count)]
                with mock.patch.object(wix_service.config, "WIX_SYNC_ENABLED", True), \
                     mock.patch.object(wix_service.config, "WIX_API_KEY", "test-key"), \
                     mock.patch.object(wix_service.config, "WIX_SITE_ID", "site-id"), \
                     mock.patch.object(wix_service.config, "WIX_COLLECTION_ID", "collection-id"), \
                     mock.patch.object(wix_service.db, "get_development", return_value=dev), \
                     mock.patch.object(wix_service.db, "get_current_drive_mapping", return_value={
                         "mapping_state": "verified", "folder_kind": "development_root",
                     }), \
                     mock.patch.object(wix_service.db, "get_wix_link", return_value=None), \
                     mock.patch.object(wix_service.db, "get_documents", return_value=[]), \
                     mock.patch.object(wix_service.db, "save_wix_link"), \
                     mock.patch.object(wix_service, "_gallery_items", return_value=gallery_items), \
                     mock.patch.object(wix_service, "_request", side_effect=[
                         {"dataItems": []},
                         {"dataItem": {"id": "gallery-item", "data": {
                             "title": "Gallery Listing", "_publishStatus": "DRAFT",
                         }}},
                         {"dataItems": [{"id": "gallery-item", "data": {
                             "title": "Gallery Listing", "_publishStatus": "DRAFT",
                         }}]},
                     ]) as request:
                    wix_service.sync_development(
                        "gallery-rental",
                        confirmation=wix_service.confirmation_token("gallery-rental"),
                        payload_override=payload,
                        generated_content_override={
                            "seo_title": "Gallery Listing for Rent",
                            "meta_description": "Studio rental",
                            "intro_html": "intro", "description_html": "description",
                            "amenities_html": "rental details",
                        },
                    )
                item_fields = request.call_args_list[1].kwargs["json"]["dataItem"]["data"]
                self.assertEqual(len(item_fields["mediagallery"]), expected_top)
                self.assertEqual(len(item_fields["mediaGalleryBottom"]), 3)
                self.assertTrue(all(item.get("title") == ""
                                    for item in item_fields["mediagallery"]
                                    + item_fields["mediaGalleryBottom"]))
                self.assertTrue(all(item.get("description") and item.get("alt")
                                    for item in item_fields["mediagallery"]
                                    + item_fields["mediaGalleryBottom"]))
                self.assertEqual(
                    [item["src"] for item in item_fields["mediaGalleryBottom"]],
                    [f"wix:image://photo-{index}" for index in range(image_count - 3, image_count)],
                )

    def test_missing_config_blocks_writes(self):
        with mock.patch.object(wix_service.config, "WIX_SYNC_ENABLED", False), \
             mock.patch.object(wix_service.config, "WIX_API_KEY", "key"), \
             mock.patch.object(wix_service.config, "WIX_SITE_ID", "site"), \
             mock.patch.object(wix_service.config, "WIX_COLLECTION_ID", "collection"):
            self.assertIn("MCP_WIX_SYNC_ENABLED=true", wix_service.missing_configuration())
            with self.assertRaisesRegex(wix_service.WixSyncError, "not configured"):
                wix_service._headers()

    def test_sync_requires_confirmation_before_any_remote_call(self):
        with mock.patch.object(wix_service.requests, "post") as post:
            with self.assertRaisesRegex(wix_service.WixSyncError, "confirmation is required"):
                wix_service.sync_development("manual-villas", confirmation="")
        post.assert_not_called()

    def test_sync_creates_remote_item_and_persists_link(self):
        dev = {
            "slug": "manual-villas", "name": "Manual Villas", "location": "Tulum",
            "zone": "Region 15", "status": "Presale", "property_type": "Villa",
            "lifecycle_state": "active", "data_state": "current",
        }
        payload = {
            "development": {"summary": "A source-backed project"},
            "structured": {"price_range": "$200,000 USD", "description": "Verified details"},
            "gallery": [], "documents": {"primary": [], "secondary": []},
        }
        with mock.patch.object(wix_service.config, "WIX_SYNC_ENABLED", True), \
             mock.patch.object(wix_service.config, "WIX_API_KEY", "test-key"), \
             mock.patch.object(wix_service.config, "WIX_SITE_ID", "site-id"), \
             mock.patch.object(wix_service.config, "WIX_COLLECTION_ID", "collection-id"), \
             mock.patch.object(wix_service.db, "get_development", return_value=dev), \
             mock.patch.object(wix_service.db, "get_current_drive_mapping", return_value={
                 "mapping_state": "verified", "folder_kind": "development_root",
             }), \
             mock.patch.object(wix_service.db, "get_wix_link", return_value=None), \
             mock.patch.object(wix_service.db, "get_documents", return_value=[]), \
             mock.patch.object(wix_service.db, "save_wix_link") as save_link, \
             mock.patch.object(wix_service.catalog, "build_payload", return_value=payload), \
             mock.patch.object(wix_service.wix_content, "get_or_generate", return_value={
                 "seo_title": "Manual Villas in Tulum | 2-Bed Villas",
                 "meta_description": "Source-backed villa details in Tulum.",
                 "intro_html": "<div><h2>Manual Villas</h2></div>",
                 "description_html": "<h2>Detailed description</h2>",
                 "amenities_html": "<h2>Amenities</h2><ul><li>Pool</li></ul>",
             }), \
             mock.patch.object(wix_service, "_request", side_effect=[
                 {"dataItems": []},
                 {"dataItem": {"id": "created-item", "data": {
                     "title": "Manual Villas", "_publishStatus": "DRAFT",
                 }}},
                 {"dataItems": [{"id": "created-item", "data": {
                     "title": "Manual Villas", "_publishStatus": "DRAFT",
                 }}]},
             ]) as request:
            result = wix_service.sync_development(
                "manual-villas", confirmation=wix_service.confirmation_token("manual-villas"),
            )

        self.assertEqual(result["action"], "created")
        self.assertEqual(result["item_id"], "created-item")
        self.assertEqual(result["draft"], True)
        self.assertEqual(result["published"], False)
        self.assertEqual(request.call_count, 3)
        self.assertEqual(request.call_args_list[1].args[0], wix_service.requests.post)
        self.assertEqual(save_link.call_count, 1)
        self.assertEqual(save_link.call_args.kwargs["last_sync_status"], "draft_saved")
        self.assertEqual(save_link.call_args.kwargs["link_state"], "draft")
        self.assertEqual(save_link.call_args.kwargs["item_id"], "created-item")

    def test_rental_sync_does_not_overwrite_same_named_sale_item(self):
        dev = {
            "slug": "green-home-rental", "name": "Green Home",
            "location": "Tulum", "zone": "Tulum", "status": "Rental",
            "property_type": "Condo", "lifecycle_state": "active", "data_state": "current",
        }
        payload = {
            "development": {"status": "Rental"},
            "structured": {"listing_type": "Rental", "description": "Two-bedroom rental.",
                           "rental_price": {"status": "found", "amount": 25000,
                                            "currency": "MXN", "period": "month"}},
            "gallery": [], "documents": {"primary": [], "secondary": []},
        }
        sale_item = {"id": "sale-item", "data": {
            "title": "Green Home", "title12": "Green Home - Tulum", "type": "Resale",
        }}
        rental_item = {"id": "rental-item", "data": {
            "title": "Green Home", "title12": "Green Home - Tulum (Rental)",
            "type": "Rental", "_publishStatus": "DRAFT",
        }}
        with mock.patch.object(wix_service.config, "WIX_SYNC_ENABLED", True), \
             mock.patch.object(wix_service.config, "WIX_API_KEY", "test-key"), \
             mock.patch.object(wix_service.config, "WIX_SITE_ID", "site-id"), \
             mock.patch.object(wix_service.config, "WIX_COLLECTION_ID", "collection-id"), \
             mock.patch.object(wix_service.db, "get_development", return_value=dev), \
             mock.patch.object(wix_service.db, "get_current_drive_mapping", return_value={
                 "mapping_state": "verified", "folder_kind": "development_root",
             }), \
             mock.patch.object(wix_service.db, "get_wix_link", return_value=None), \
             mock.patch.object(wix_service.db, "get_documents", return_value=[]), \
             mock.patch.object(wix_service.db, "save_wix_link") as save_link, \
             mock.patch.object(wix_service.catalog, "build_payload", return_value=payload), \
             mock.patch.object(wix_service.wix_content, "get_or_generate", return_value={
                 "seo_title": "Green Home Rental", "meta_description": "Monthly rent",
                 "intro_html": "<p>For rent</p>", "description_html": "<p>Rental home</p>",
                 "amenities_html": "<h2>Rental details</h2>",
             }), \
             mock.patch.object(wix_service, "_request", side_effect=[
                 {"dataItems": [sale_item]},
                 {"dataItem": {"id": "rental-item", "data": rental_item["data"]}},
                 {"dataItems": [rental_item]},
             ]) as request:
            result = wix_service.sync_development(
                "green-home-rental",
                confirmation=wix_service.confirmation_token("green-home-rental"),
            )

        self.assertEqual(result["action"], "created")
        self.assertEqual(result["item_id"], "rental-item")
        self.assertEqual(request.call_args_list[1].kwargs["json"]["dataItem"]["data"]["type"], "Rental")
        self.assertEqual(
            request.call_args_list[1].kwargs["json"]["dataItem"]["data"]["link-recipes-title"],
            "/real-estate-listings/green-home---tulum-rental",
        )
        self.assertEqual(save_link.call_args.kwargs["item_id"], "rental-item")


class AutomaticWixUpdateTest(unittest.TestCase):
    """An automatic update is pinned to the linked item, never a re-resolution.

    The worker used to call the same operator upsert for an automatic job, so a
    missing or moved link fell through to slug/title matching or a create. These
    cases pin the update-only contract: exact link, exact ID, no adoption and no
    create. The operator upsert is exercised separately and stays unchanged.
    """

    DEV = {
        "slug": "manual-villas", "name": "Manual Villas", "location": "Tulum",
        "zone": "Region 15", "status": "Presale", "property_type": "Villa",
        "lifecycle_state": "active", "data_state": "current",
    }
    PAYLOAD = {
        "development": {"summary": "A source-backed project"},
        "structured": {"price_range": "$200,000 USD", "description": "Verified details"},
        "gallery": [], "documents": {"primary": [], "secondary": []},
    }
    GENERATED = {
        "seo_title": "Manual Villas in Tulum | 2-Bed Villas",
        "meta_description": "Source-backed villa details in Tulum.",
        "intro_html": "<div><h2>Manual Villas</h2></div>",
        "description_html": "<h2>Detailed description</h2>",
        "amenities_html": "<h2>Amenities</h2><ul><li>Pool</li></ul>",
    }

    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        for name, value in (
            ("WIX_SYNC_ENABLED", True),
            ("WIX_API_KEY", "test-key"),
            ("WIX_SITE_ID", "site-id"),
            ("WIX_COLLECTION_ID", "collection-id"),
            ("WIX_LISTINGS_SITE_ID", "site-id"),
            ("WIX_LISTINGS_COLLECTION", "collection-id"),
            ("WIX_HEADLESS_ENABLED", False),
        ):
            self.stack.enter_context(mock.patch.object(wix_service.config, name, value))
        self.stack.enter_context(mock.patch.object(
            wix_service.db, "get_development", return_value=dict(self.DEV)))
        self.stack.enter_context(mock.patch.object(
            wix_service.db, "get_current_drive_mapping",
            return_value={"mapping_state": "verified", "folder_kind": "development_root"}))
        self.stack.enter_context(mock.patch.object(
            wix_service.db, "get_documents", return_value=[]))
        # A current source: these cases pin the update contract, not expiry
        # (any expired listing takes the D4 expiry write).
        self.stack.enter_context(mock.patch.object(
            wix_service.freshness_module, "state_for",
            return_value={"state": wix_service.freshness_module.FRESH, "as_of": "2026-12-01",
                          "verdict_allowed": True, "text": "Prices current.",
                          "text_es": "Precios vigentes."}))
        self.stack.enter_context(mock.patch.object(
            wix_service.catalog, "build_payload", return_value=dict(self.PAYLOAD)))
        self.generate = self.stack.enter_context(mock.patch.object(
            wix_service.wix_content, "get_or_generate", return_value=dict(self.GENERATED)))
        self.gallery_items = self.stack.enter_context(mock.patch.object(
            wix_service, "_gallery_items", wraps=wix_service._gallery_items))
        self.save_link = self.stack.enter_context(
            mock.patch.object(wix_service.db, "save_wix_link"))

    def link(self, **overrides):
        value = {
            "dev_slug": self.DEV["slug"], "site_id": "site-id",
            "collection_id": "collection-id", "item_id": "item-1",
            "link_state": "linked",
        }
        value.update(overrides)
        return value

    def remote_item(self, item_id="item-1", **data):
        return {"dataItem": {"id": item_id, "data": {
            "title": "Manual Villas", "_publishStatus": "PUBLISHED", **data,
        }}}

    def sync(self, **kwargs):
        return wix_service.sync_development(
            self.DEV["slug"],
            confirmation=wix_service.confirmation_token(self.DEV["slug"]),
            **kwargs,
        )

    def test_the_correct_automatic_path_updates_exactly_the_pinned_item(self):
        with mock.patch.object(wix_service.db, "get_wix_link", return_value=self.link()), \
             mock.patch.object(wix_service, "_request", side_effect=[
                 self.remote_item(),
                 self.remote_item(),
                 {"dataItems": [self.remote_item()["dataItem"]]},
             ]) as request:
            result = self.sync(expected_item_id="item-1")

        self.assertEqual(result["action"], "updated")
        self.assertEqual(result["item_id"], "item-1")
        # The only lookup is the exact item; the write is a PUT to that id.
        self.assertIs(request.call_args_list[0].args[0], wix_service.requests.get)
        self.assertTrue(request.call_args_list[0].args[1].endswith("/items/item-1"))
        self.assertIs(request.call_args_list[1].args[0], wix_service.requests.put)
        self.assertTrue(request.call_args_list[1].args[1].endswith("/items/item-1"))
        creates = [call for call in request.call_args_list
                   if call.args[0] is wix_service.requests.post
                   and call.args[1].endswith("/items")]
        self.assertEqual(creates, [])
        self.assertEqual(self.save_link.call_args.kwargs["item_id"], "item-1")
        self.assertEqual(self.save_link.call_args.kwargs["link_state"], "linked")

    def test_an_expired_source_without_a_publication_writes_only_the_expiry(self):
        """D4: price, notice and confidence change; every other live field stays."""
        expired = {"state": wix_service.freshness_module.EXPIRED, "as_of": "2026-12-05",
                   "source_state": "unreachable", "verdict_allowed": False,
                   "text": "x", "text_es": "y"}
        live = self.remote_item(description="<p>Live text</p>", priceFrom=250000,
                                priceOnRequest=False, bedsFrom=2, summaryEs="<p>ES</p>")
        with mock.patch.object(wix_service.config, "WIX_HEADLESS_ENABLED", True), \
             mock.patch.object(wix_service.db, "get_wix_link", return_value=self.link()), \
             mock.patch.object(wix_service.db, "get_latest_publication_revision",
                               return_value=None), \
             mock.patch.object(wix_service.db, "get_current_drive_mapping",
                               return_value=None), \
             mock.patch.object(wix_service.freshness_module, "state_for",
                               return_value=expired), \
             mock.patch.object(wix_service, "_listing_confidence_fields",
                               return_value={"confidence": "low"}), \
             mock.patch.object(wix_service, "_request", side_effect=[
                 live, live, {"dataItems": [live["dataItem"]]},
             ]) as request:
            self.assertEqual(wix_service.sync_blockers(self.DEV["slug"]), [])
            self.sync()
        self.generate.assert_not_called()
        self.gallery_items.assert_not_called()
        puts = [call for call in request.call_args_list
                if call.args[0] is wix_service.requests.put]
        self.assertEqual(len(puts), 1)
        data = puts[0].kwargs["json"]["dataItem"]["data"]
        self.assertEqual(data["description"], "<p>Live text</p>")
        self.assertEqual(data["bedsFrom"], 2)
        self.assertEqual(data["summaryEs"], "<p>ES</p>")
        self.assertIsNone(data["priceFrom"])
        self.assertEqual(data["confidence"], "low")

    def test_a_missing_link_is_blocked_without_a_lookup_or_a_create(self):
        with mock.patch.object(wix_service.db, "get_wix_link", return_value=None), \
             mock.patch.object(wix_service, "_request") as request:
            with self.assertRaisesRegex(
                wix_service.WixSyncError, "no linked Wix item",
            ):
                self.sync(expected_item_id="item-1")
        request.assert_not_called()
        self.generate.assert_not_called()
        self.gallery_items.assert_not_called()
        self.save_link.assert_not_called()

    def test_a_changed_link_is_blocked_without_a_lookup_or_a_create(self):
        with mock.patch.object(
                wix_service.db, "get_wix_link",
                return_value=self.link(item_id="item-2")), \
             mock.patch.object(wix_service, "_request") as request:
            with self.assertRaisesRegex(
                wix_service.WixSyncError, "changed since the job was queued",
            ):
                self.sync(expected_item_id="item-1")
        request.assert_not_called()
        self.generate.assert_not_called()
        self.gallery_items.assert_not_called()
        self.save_link.assert_not_called()

    def test_a_non_live_link_is_never_repurposed(self):
        for state in ("draft", "retired", "held", "unlinked"):
            with self.subTest(state=state), \
                 mock.patch.object(
                     wix_service.db, "get_wix_link",
                     return_value=self.link(link_state=state)), \
                 mock.patch.object(wix_service, "_request") as request:
                with self.assertRaisesRegex(
                    wix_service.WixSyncError, "not live",
                ):
                    self.sync(expected_item_id="item-1")
                request.assert_not_called()
        self.generate.assert_not_called()
        self.gallery_items.assert_not_called()
        self.save_link.assert_not_called()

    def test_a_link_on_another_target_is_blocked(self):
        for overrides in ({"site_id": "other-site"}, {"collection_id": "Recipes"}):
            with self.subTest(overrides=overrides), \
                 mock.patch.object(
                     wix_service.db, "get_wix_link",
                     return_value=self.link(**overrides)), \
                 mock.patch.object(wix_service, "_request") as request:
                with self.assertRaisesRegex(
                    wix_service.WixSyncError, "not the configured listings target",
                ):
                    self.sync(expected_item_id="item-1")
                request.assert_not_called()
        self.generate.assert_not_called()
        self.gallery_items.assert_not_called()
        self.save_link.assert_not_called()

    def test_a_different_remote_id_is_refused_before_any_write(self):
        with mock.patch.object(wix_service.db, "get_wix_link", return_value=self.link()), \
             mock.patch.object(
                 wix_service, "_request",
                 return_value=self.remote_item(item_id="item-2")) as request:
            with self.assertRaisesRegex(
                wix_service.WixSyncError, "different item than the queued target",
            ):
                self.sync(expected_item_id="item-1")
        self.assertEqual(request.call_count, 1)
        self.assertIs(request.call_args.args[0], wix_service.requests.get)
        self.generate.assert_not_called()
        self.gallery_items.assert_not_called()
        self.save_link.assert_not_called()

    def test_a_same_id_404_recovers_the_exact_item_and_updates_it(self):
        def fake_request(method, url, **kwargs):
            if method is wix_service.requests.get:
                raise wix_service.WixSyncError(
                    "Wix API returned HTTP 404", status_code=404)
            if method is wix_service.requests.put:
                return self.remote_item()
            return {"dataItems": [self.remote_item()["dataItem"]]}

        with mock.patch.object(wix_service.db, "get_wix_link", return_value=self.link()), \
             mock.patch.object(wix_service, "_request", side_effect=fake_request) as request:
            result = self.sync(expected_item_id="item-1")

        self.assertEqual(result["action"], "updated")
        self.assertEqual(result["item_id"], "item-1")
        self.assertFalse(any(
            call.args[0] is wix_service.requests.post
            and call.args[1].endswith("/items")
            for call in request.call_args_list
        ))

    def test_an_unidentified_remote_response_fails_closed(self):
        unidentified = {"dataItem": {"data": {
            "title": "Manual Villas", "_publishStatus": "PUBLISHED",
        }}}
        with mock.patch.object(wix_service.db, "get_wix_link", return_value=self.link()), \
             mock.patch.object(wix_service, "_request",
                               return_value=unidentified) as request:
            with self.assertRaisesRegex(
                wix_service.WixSyncError, "did not identify the pinned item",
            ):
                self.sync(expected_item_id="item-1")
        self.assertEqual(request.call_count, 1)
        self.generate.assert_not_called()
        self.gallery_items.assert_not_called()
        self.save_link.assert_not_called()

    def test_a_draft_remote_item_fails_closed(self):
        with mock.patch.object(wix_service.db, "get_wix_link", return_value=self.link()), \
             mock.patch.object(
                 wix_service, "_request",
                 return_value=self.remote_item(_publishStatus="DRAFT")) as request:
            with self.assertRaisesRegex(
                wix_service.WixSyncError, "pinned Wix item is not live",
            ):
                self.sync(expected_item_id="item-1")
        self.assertEqual(request.call_count, 1)
        self.generate.assert_not_called()
        self.gallery_items.assert_not_called()
        self.save_link.assert_not_called()

    def test_an_unpublished_remote_item_fails_closed(self):
        with mock.patch.object(wix_service.db, "get_wix_link", return_value=self.link()), \
             mock.patch.object(
                 wix_service, "_request",
                 return_value=self.remote_item(published=False)) as request:
            with self.assertRaisesRegex(
                wix_service.WixSyncError, "pinned Wix item is not live",
            ):
                self.sync(expected_item_id="item-1")
        self.assertEqual(request.call_count, 1)
        self.generate.assert_not_called()
        self.gallery_items.assert_not_called()
        self.save_link.assert_not_called()

    def test_a_same_id_404_recovery_to_a_draft_fails_closed(self):
        def fake_request(method, url, **kwargs):
            if method is wix_service.requests.get:
                raise wix_service.WixSyncError(
                    "Wix API returned HTTP 404", status_code=404)
            return {"dataItems": [self.remote_item(_publishStatus="DRAFT")["dataItem"]]}

        with mock.patch.object(wix_service.db, "get_wix_link", return_value=self.link()), \
             mock.patch.object(wix_service, "_request", side_effect=fake_request):
            with self.assertRaisesRegex(
                wix_service.WixSyncError, "pinned Wix item is not live",
            ):
                self.sync(expected_item_id="item-1")
        self.generate.assert_not_called()
        self.gallery_items.assert_not_called()
        self.save_link.assert_not_called()

    def test_the_local_pin_is_rechecked_before_the_listing_write(self):
        links = [self.link(), self.link(item_id="item-2")]
        with mock.patch.object(wix_service.db, "get_wix_link", side_effect=links), \
             mock.patch.object(wix_service, "_request", side_effect=[
                 self.remote_item(),
                 self.remote_item(),
                 {"dataItems": [self.remote_item()["dataItem"]]},
             ]) as request:
            with self.assertRaisesRegex(
                wix_service.WixSyncError, "changed since the job was queued",
            ):
                self.sync(expected_item_id="item-1")
        # Generation ran before the re-check; the listing write did not.
        self.assertTrue(self.generate.called)
        self.assertTrue(self.gallery_items.called)
        writes = [call for call in request.call_args_list
                  if call.args[0] in (wix_service.requests.put, wix_service.requests.post)]
        self.assertEqual(writes, [])
        self.save_link.assert_not_called()

    def test_the_operator_path_keeps_the_synthetic_id_fallback(self):
        unidentified = {"dataItem": {"data": {
            "title": "Manual Villas", "_publishStatus": "PUBLISHED",
        }}}
        with mock.patch.object(wix_service.db, "get_wix_link", return_value=self.link()), \
             mock.patch.object(wix_service, "_request", side_effect=[
                 unidentified,
                 self.remote_item(),
                 {"dataItems": [self.remote_item()["dataItem"]]},
             ]) as request:
            result = self.sync()

        self.assertEqual(result["action"], "updated")
        self.assertEqual(result["item_id"], "item-1")
        self.assertEqual(
            request.call_args_list[1].kwargs["json"]["dataItem"]["id"], "item-1")
        self.assertEqual(self.save_link.call_args.kwargs["item_id"], "item-1")

    def test_the_operator_upsert_still_updates_the_linked_item(self):
        """No expected_item_id is the reviewed operator path: it still upserts."""
        with mock.patch.object(wix_service.db, "get_wix_link", return_value=self.link()), \
             mock.patch.object(wix_service, "_request", side_effect=[
                 self.remote_item(),
                 self.remote_item(),
                 {"dataItems": [self.remote_item()["dataItem"]]},
             ]) as request:
            result = self.sync()

        self.assertEqual(result["action"], "updated")
        self.assertEqual(result["item_id"], "item-1")
        self.assertTrue(request.call_args_list[0].args[1].endswith("/items/item-1"))
        self.assertIs(request.call_args_list[1].args[0], wix_service.requests.put)


class OmittedFactDeliverySyncTest(unittest.TestCase):
    """The write is a projection of the payload the review authorised.

    `sync_development` threads the publication revision's `review_omitted_fields`
    into the field map, so a fact the review withheld is not delivered by a route
    the payload no longer carries: the map re-derives bedroom counts out of the
    unit-type prose, and the revision's record is what suppresses them.
    """

    DEV = {
        "slug": "manual-villas", "name": "Manual Villas", "location": "Tulum",
        "zone": "Centro", "status": "Presale", "property_type": "Villa",
        "lifecycle_state": "active", "data_state": "current",
    }
    PAYLOAD = {
        "development": {"summary": "A source-backed project"},
        "structured": {
            "price_range": "$200,000 USD", "currency": "USD",
            "unit_types": "1-4 Bedroom", "description": "Verified details",
        },
        "gallery": [], "documents": {"primary": [], "secondary": []},
    }
    GENERATED = {
        "seo_title": "Manual Villas in Tulum",
        "meta_description": "Source-backed villa details in Tulum.",
        "intro_html": "<p>Manual Villas</p>",
        "description_html": "<p>Verified details</p>",
        "amenities_html": "<h2>Amenities</h2><ul><li>Pool</li></ul>",
    }

    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        for name, value in (
            ("WIX_SYNC_ENABLED", True),
            ("WIX_API_KEY", "test-key"),
            ("WIX_SITE_ID", "site-id"),
            ("WIX_COLLECTION_ID", "collection-id"),
            ("WIX_LISTINGS_SITE_ID", "site-id"),
            ("WIX_LISTINGS_COLLECTION", "collection-id"),
            ("WIX_HEADLESS_ENABLED", True),
        ):
            self.stack.enter_context(mock.patch.object(wix_service.config, name, value))
        self.stack.enter_context(mock.patch.object(
            wix_service.db, "get_development", return_value=dict(self.DEV)))
        self.stack.enter_context(mock.patch.object(
            wix_service.db, "get_current_drive_mapping",
            return_value={"mapping_state": "verified", "folder_kind": "development_root"}))
        self.stack.enter_context(mock.patch.object(
            wix_service.db, "get_wix_link", return_value=None))
        self.stack.enter_context(mock.patch.object(
            wix_service.db, "get_documents", return_value=[]))
        self.stack.enter_context(mock.patch.object(
            wix_service.db, "save_wix_link"))
        self.stack.enter_context(mock.patch.object(
            wix_service.db, "record_publication", return_value={"id": 1}))
        self.stack.enter_context(mock.patch.object(
            wix_service, "_headers", return_value={}))
        self.stack.enter_context(mock.patch.object(
            wix_service, "_gallery_items", return_value=[]))
        self.stack.enter_context(mock.patch.object(
            wix_service, "_find_listings_item_by_slug", return_value=None))
        self.stack.enter_context(mock.patch.object(
            wix_service.wix_content, "get_or_generate",
            return_value=dict(self.GENERATED)))
        self.created = {
            "id": "item-9",
            "data": {"title": "Manual Villas", "_publishStatus": "PUBLISHED"},
        }
        self.stack.enter_context(mock.patch.object(
            wix_service, "_query_dev_candidates",
            side_effect=[[], [self.created]]))
        self.stack.enter_context(mock.patch.object(
            wix_service.freshness_module, "state_for",
            return_value={"state": "fresh", "as_of": "2026-12-01", "age_days": 5,
                          "document": "Prices.pdf", "doc_type": "price_list",
                          "reason": "", "verdict_allowed": True, "text": "x"}))

    def revision(self, omitted):
        return {
            "id": 7, "status": "succeeded", "payload": dict(self.PAYLOAD),
            "review_omitted_fields": list(omitted),
        }

    def sync(self, revision, **kwargs):
        with mock.patch.object(
                wix_service.db, "get_latest_publication_revision",
                return_value=revision), \
             mock.patch.object(wix_service, "_request", side_effect=[
                 {"dataItem": dict(self.created)},
             ]) as request:
            result = wix_service.sync_development(
                self.DEV["slug"],
                confirmation=wix_service.confirmation_token(self.DEV["slug"]),
                payload_override=dict(self.PAYLOAD),
                payload_approved=True,
                **kwargs,
            )
        writes = [call for call in request.call_args_list
                  if call.args[1].endswith("/wix-data/v2/items")]
        self.assertEqual(len(writes), 1)
        return result, writes[0].kwargs["json"]["dataItem"]["data"]

    def test_the_revisions_omitted_fields_are_withheld_from_the_write(self):
        result, submitted = self.sync(self.revision(["bedrooms_min", "bedrooms_max"]))
        self.assertEqual(result["status"], "succeeded")
        # Withheld, and cleared explicitly so no previous value survives.
        self.assertIsNone(submitted.get("bedsFrom"))
        self.assertIsNone(submitted.get("bedsTo"))
        self.assertNotIn("bed", submitted)

    def test_without_the_omission_the_regex_fallback_still_delivers(self):
        _result, submitted = self.sync(self.revision([]))
        self.assertEqual(submitted.get("bedsFrom"), 4)

    def test_an_explicit_omitted_argument_pins_the_named_revision(self):
        _result, submitted = self.sync(
            self.revision([]), omitted=["bedrooms_min"],
        )
        self.assertIsNone(submitted.get("bedsFrom"))
        self.assertIsNone(submitted.get("bedsTo"))


class PriceFreezeTest(unittest.TestCase):
    """The freeze absorbs exchange-rate drift, never a price that is wrong."""

    LIVE = {"priceFrom": 94909.0, "priceTo": 162948.0, "currency": "USD"}

    def test_drift_within_tolerance_keeps_the_live_price(self):
        self.assertTrue(wix_service._price_is_frozen(
            self.LIVE, "MXN 1,600,000", "MXN 1,600,000",
            {"priceFrom": 92000.0, "priceTo": 158000.0, "currency": "USD"}))

    def test_a_figure_beyond_tolerance_is_rewritten(self):
        # Measured lik-xelba 2026-12-23: live 94,909 against today's 85,326.
        self.assertFalse(wix_service._price_is_frozen(
            self.LIVE, "MXN 1,600,000", "MXN 1,600,000",
            {"priceFrom": 85326.0, "priceTo": 146496.0, "currency": "USD"}))

    def test_a_new_upper_bound_is_rewritten(self):
        # marina-aqua: a new sheet added a range the frozen row did not have.
        self.assertFalse(wix_service._price_is_frozen(
            {"priceFrom": 600000.0, "currency": "USD"}, "USD 600,000", "USD 600,000",
            {"priceFrom": 600000.0, "priceTo": 749730.0, "currency": "USD"}))

    def test_a_changed_source_range_is_rewritten(self):
        self.assertFalse(wix_service._price_is_frozen(
            self.LIVE, "MXN 1,600,000", "MXN 1,500,000",
            {"priceFrom": 94909.0, "priceTo": 162948.0, "currency": "USD"}))
