# -*- coding: utf-8 -*-
"""Focused tests for the explicit Wix bridge."""
import unittest
import tempfile
from pathlib import Path
from unittest import mock

from mcp_server import wix_service


class WixFieldMappingTest(unittest.TestCase):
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

    def test_preview_uses_stable_pdf_urls_without_copying_until_sync(self):
        dev = {"slug": "manual-villas", "name": "Manual Villas", "location": "Tulum"}
        payload = {
            "documents": {"primary": [{"name": "Brochure.pdf"}], "secondary": []},
            "structured": {},
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            local = Path(temp_dir) / "source.pdf"
            local.write_bytes(b"source pdf")
            public_dir = Path(temp_dir) / "public"
            document = {"drive_name": "Brochure.pdf", "local_path": str(local)}
            with mock.patch.object(wix_service.db, "get_documents", return_value=[document]), \
                 mock.patch.object(wix_service.config, "WIRE_DOC_DIR", public_dir), \
                 mock.patch.object(wix_service.config, "WIRE_DOC_BASE_URL", "https://static.example/docs"):
                preview_fields = wix_service.build_fields(dev, payload)
                self.assertFalse(public_dir.exists())
                sync_fields = wix_service.build_fields(dev, payload, copy_source_pdfs=True)
            self.assertIn("Source documents", preview_fields["introduction22"])
            self.assertIn("https://static.example/docs/manual-villas-", preview_fields["introduction22"])
            self.assertTrue(public_dir.exists())
            self.assertIn("Source documents", sync_fields["introduction22"])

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
        self.assertNotIn(wix_service.WIX_FIELD_BY_KEY["listing_type"], fields)
        self.assertEqual(fields["shortDescription1"], fields["metaDescription"])

    def test_wix_does_not_guess_presale_when_listing_type_is_unknown(self):
        dev = {
            "slug": "unknown-type", "name": "Unknown Type", "location": "Tulum",
            "status": "Active",
        }
        with mock.patch.object(wix_service.db, "get_documents", return_value=[]):
            fields = wix_service.build_fields(dev, {"structured": {"description": "Source facts."}})
        self.assertNotIn(wix_service.WIX_FIELD_BY_KEY["listing_type"], fields)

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
        self.assertIn("350 m² built", fields["metaDescription"])
        self.assertIn("500 m² lot", fields["metaDescription"])
        html = fields["introduction22"]
        self.assertIn("Built Area:</strong> 350 m²", html)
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
        with mock.patch.object(wix_service, "_ensure_wix_media_folder",
                               return_value="aak-folder-id"), \
             mock.patch.object(wix_service.db, "list_wix_media_cache", return_value=[]), \
             mock.patch.object(wix_service.db, "get_documents", return_value=[document]), \
             mock.patch.object(wix_service.db, "get_wix_media_cache", return_value=None), \
             mock.patch.object(wix_service.db, "save_wix_media_cache") as save_cache, \
             mock.patch.object(wix_service, "_request", return_value={"file": {
                 "id": "wix-file-1.jpg", "url": "https://static.wixstatic.com/media/file.jpg",
                 "displayName": "Furnished living room", "parentFolderId": "aak-folder-id",
                 "media": {"width": 1200, "height": 800},
             }}) as request:
            result = wix_service._gallery_items(dev, payload, {"Authorization": "test"})

        self.assertEqual(request.call_args.kwargs["json"]["parentFolderId"], "aak-folder-id")
        self.assertIsNone(result[0]["title"])
        self.assertEqual(result[0]["description"], "Furnished living room")
        self.assertEqual(result[0]["alt"], "Furnished living room")
        save_cache.assert_called_once()

    def test_cached_gallery_media_is_moved_and_cache_kept_in_project_folder(self):
        dev = {"slug": "aak-g01", "name": "AAK G01"}
        payload = {"gallery": [{
            "name": "IMG_1.jpg", "url": "https://static.example/img-1.jpg",
            "caption": "Furnished living room",
        }]}
        document = {"drive_name": "IMG_1.jpg", "drive_file_id": "drive-file-1",
                    "local_path": "/storage/IMG_1.webp"}
        cached_file = {"id": "wix-file-1.jpg", "parentFolderId": "media-root"}
        with mock.patch.object(wix_service, "_ensure_wix_media_folder",
                               return_value="aak-folder-id"), \
             mock.patch.object(wix_service.db, "list_wix_media_cache", return_value=[]), \
             mock.patch.object(wix_service.db, "get_documents", return_value=[document]), \
             mock.patch.object(wix_service.db, "get_wix_media_cache", return_value={
                 "wix_image_uri": "wix:image://v1/wix-file-1.jpg/aak-g01-1.webp",
                 "file": cached_file,
             }), \
             mock.patch.object(wix_service.db, "save_wix_media_cache") as save_cache, \
             mock.patch.object(wix_service, "_request", return_value={"file": {
                 "id": "wix-file-1.jpg", "parentFolderId": "aak-folder-id",
             }}) as request:
            result = wix_service._gallery_items(dev, payload, {"Authorization": "test"})

        self.assertTrue(request.call_args.args[1].endswith("/files/update-file-descriptor"))
        self.assertEqual(request.call_args.kwargs["json"]["file"]["parentFolderId"],
                         "aak-folder-id")
        self.assertEqual(result[0]["title"], None)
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
                    "type": "image", "src": f"wix:image://photo-{index}", "title": None,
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
                self.assertTrue(all(item.get("title") is None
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
