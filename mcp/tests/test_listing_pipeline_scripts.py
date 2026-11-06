# -*- coding: utf-8 -*-
"""Unit tests for the staged Property Listings helper scripts."""
import unittest
import importlib.util
import json
import tempfile
import os
from pathlib import Path
from unittest import mock
from types import SimpleNamespace


def _load_script(name: str):
    path = Path(__file__).resolve().parent.parent / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


create_listing_from_mcp = _load_script("create_listing_from_mcp")
complete_listing_from_mcp = _load_script("complete_listing_from_mcp")
sync_webflow_price_docs = _load_script("sync_webflow_price_docs")
backfill_price_sqm = _load_script("backfill_price_sqm")


class ListingPipelineScriptTest(unittest.TestCase):
    @staticmethod
    def _valid_brief_response(listing_type="RESALE"):
        risk_heading = (
            "Asset Condition &amp; Legal" if listing_type == "RESALE"
            else "Developer Profile &amp; Status"
        )
        return json.dumps({
            "analysis_html": (
                '<div class="report-container"><h3>Analyst Verdict</h3>'
                '<p>Asset thesis.</p><p>Conditional rationale.</p>'
                '<strong>Bull Case:</strong><p>Conditional upside.</p>'
                '<strong>Bear Case:</strong><p>Conditional risk.</p>'
                '<h3>Valuation &amp; Yield Logic</h3>'
                '<li><strong>Entry Basis:</strong> Comparables required.</li>'
                '<li><strong>Rental Demand:</strong> Positioning only.</li>'
                '<li><strong>Asset Differentiation:</strong> Documented features.</li>'
                '<h4>Location Maturity</h4>'
                f'<h4>{risk_heading}</h4><p>Status: verify.</p>'
                '<h4>Diligence Gaps</h4><p>Verification items.</p></div>'
            ),
            "executive_summary_html": (
                "<div><strong>Asset Profile</strong><strong>Financial Logic</strong>"
                "<strong>Location Alpha</strong><strong>Risk Assessment</strong></div>"
            ),
            "metadata": {
                "rating_tier": "Fair",
                "alpha_score": None,
                "delivery_date_display": "Availability to verify",
                "developer_name_final": "N/A",
            },
            "research_sources": [],
        })

    def test_publication_snapshot_helpers_prefer_pinned_values(self):
        payload = {
            "structured": {"description": "Pinned"},
            "price_per_sqm": {"currency": "USD", "values": {"studio": 2500}},
            "size_m2_min": 40,
            "size_m2_max": 60,
        }
        with mock.patch.dict(
            os.environ,
            {create_listing_from_mcp.publication_snapshot.PAYLOAD_ENV:
             json.dumps(payload)},
            clear=False,
        ):
            snapshot = create_listing_from_mcp.publication_snapshot.load_payload()

        self.assertEqual(
            create_listing_from_mcp.publication_snapshot.structured(
                snapshot, {
                    "description": "Mutable",
                    "size_m2_min": 118, "size_m2_max": 118,
                    "bedrooms_min": 2, "bedrooms_max": 3,
                },
            ),
            {"description": "Pinned", "size_m2_min": 118, "size_m2_max": 118,
             "bedrooms_min": 2, "bedrooms_max": 3},
        )
        self.assertEqual(
            create_listing_from_mcp.publication_snapshot.price_sqm_rows(snapshot),
            [{"currency": "USD", "studio": 2500,
              "size_m2_min": 40, "size_m2_max": 60}],
        )

    def test_publication_snapshot_normalizes_old_encoded_description(self):
        snapshot = {"structured": {"description": "Tulum&amp;#x27;s"}}

        self.assertEqual(
            create_listing_from_mcp.publication_snapshot.structured(snapshot),
            {"description": "Tulum's"},
        )

    def test_publication_snapshot_filters_grouped_source_documents(self):
        snapshot = {
            "documents": {
                "primary": [{"type": "price_list", "name": "prices.pdf"}],
                "secondary": [{"type": "developer_profile", "name": "cv.pdf"}],
            },
        }
        docs = [
            {"drive_file_id": "price", "drive_name": "prices.pdf"},
            {"drive_file_id": "profile", "drive_name": "cv.pdf"},
            {"drive_file_id": "other", "drive_name": "other.pdf"},
        ]

        filtered = create_listing_from_mcp.publication_snapshot.filter_documents(
            docs, snapshot, "documents",
        )

        self.assertEqual(
            [doc["drive_file_id"] for doc in filtered], ["price", "profile"],
        )

    def test_image_metadata_matches_compressed_local_file(self):
        name, mime = create_listing_from_mcp.image_upload_metadata(
            {"drive_name": "1 Recamara"}, Path("/tmp/file.webp"), "alto-mare",
        )

        self.assertEqual(name, "1-Recamara.webp")
        self.assertEqual(mime, "image/webp")

    def test_image_metadata_replaces_original_extension(self):
        name, mime = create_listing_from_mcp.image_upload_metadata(
            {"drive_name": "Acceso.png"}, Path("/tmp/file.webp"), "alto-mare",
        )

        self.assertEqual(name, "Acceso.webp")
        self.assertEqual(mime, "image/webp")

    def test_webflow_slider_keeps_all_ten_images_in_curated_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            selected = []
            for index in range(10):
                path = Path(tmp) / f"image-{index}.jpg"
                path.write_bytes(b"image")
                selected.append({
                    "drive_name": f"IMG_{index:04d}.jpg",
                    "local_path": str(path),
                    "caption": f"Curated view {index}",
                    "caption_category": "interior" if index < 7 else "amenity",
                })

            with mock.patch.object(
                create_listing_from_mcp, "upload_image",
                side_effect=lambda _site, _path, name, _mime: f"https://assets.test/{name}",
            ):
                fields = create_listing_from_mcp.upload_image_fields(
                    "site", "magia-102g", "Magia 102G", selected,
                )

        self.assertEqual(len(fields["slider-images"]), 10)
        self.assertEqual(
            [image["alt"] for image in fields["slider-images"]],
            [f"Curated view {index}" for index in range(10)],
        )

    def test_image_selection_retains_an_amenity_image(self):
        images = [{"drive_file_id": str(i)} for i in range(10)]
        images.append({"drive_file_id": "amenity", "caption_category": "amenity"})

        selected = create_listing_from_mcp.select_image_documents(images)

        self.assertEqual(len(selected), 10)
        self.assertIn("amenity", {doc["drive_file_id"] for doc in selected})

    def test_image_selection_preserves_approved_pinned_gallery_order(self):
        images = [
            {"drive_file_id": "living", "drive_name": "Living room.jpg",
             "is_real_estate": 1},
            {"drive_file_id": "bedroom", "drive_name": "Bedroom.jpg",
             "is_real_estate": 1},
            {"drive_file_id": "pool", "drive_name": "Pool.jpg",
             "is_real_estate": 1},
        ]

        selected = create_listing_from_mcp.select_image_documents(
            images, limit=10, preserve_order=True,
        )

        self.assertEqual(
            [doc["drive_file_id"] for doc in selected],
            ["living", "bedroom", "pool"],
        )

    def test_image_selection_excludes_construction_updates(self):
        images = [
            {"drive_file_id": "construction", "fresh_tag": "construction"},
            {"drive_file_id": "marketing"},
            {"drive_file_id": "amenity", "caption_category": "amenity"},
        ]

        selected = create_listing_from_mcp.select_image_documents(images)

        self.assertNotIn("construction", {doc["drive_file_id"] for doc in selected})
        self.assertEqual(
            {doc["drive_file_id"] for doc in selected}, {"marketing", "amenity"},
        )

    def test_image_documents_excludes_construction_updates(self):
        with tempfile.TemporaryDirectory() as tmp:
            marketing_path = Path(tmp) / "marketing.webp"
            construction_path = Path(tmp) / "construction.webp"
            marketing_path.write_bytes(b"marketing")
            construction_path.write_bytes(b"construction")
            docs = [
                {"drive_file_id": "construction", "mime_type": "image/webp",
                 "local_path": str(construction_path),
                 "fresh_tag": "construction"},
                {"drive_file_id": "marketing", "mime_type": "image/webp",
                 "local_path": str(marketing_path)},
            ]

            images = create_listing_from_mcp.image_documents(docs)

        self.assertEqual([doc["drive_file_id"] for doc in images], ["marketing"])

    def test_existing_construction_image_fields_are_replaced(self):
        construction_caption = "Excavation site with sandy ground"
        current = {
            "thumbnail-image": {"url": "old", "alt": construction_caption},
            "slider-images": [{"url": "old", "alt": construction_caption}],
            "amenity-slider": [{"url": "amenity", "alt": "Pool"}],
        }
        candidates = {
            "thumbnail-image": {"url": "new-thumb"},
            "slider-images": [{"url": "new-slider"}],
        }
        stale_fields = create_listing_from_mcp.construction_image_fields(
            current, [{"fresh_tag": "construction", "caption": construction_caption}],
        )

        changed = create_listing_from_mcp.replace_construction_image_fields(
            current, candidates, stale_fields,
        )

        self.assertEqual(changed["thumbnail-image"]["url"], "new-thumb")
        self.assertEqual(changed["slider-images"][0]["url"], "new-slider")
        self.assertNotIn("amenity-slider", changed)

    def test_force_full_gallery_replaces_old_image_slots_and_clears_excess_slots(self):
        current = {
            "thumbnail-image": {"url": "bathroom-old"},
            "square-image-1": {"url": "bathroom-old"},
            "square-image-2": {"url": "bathroom-old-2"},
            "square-image-3": {"url": "bathroom-old-3"},
            "square-image-4": {"url": "bathroom-old-4"},
            "square-image-5": {"url": "bathroom-old-5"},
            "slider-images": [{"url": "bathroom-old"}],
            "amenity-slider": [{"url": "old-amenity"}],
        }
        candidates = {
            "thumbnail-image": {"url": "pool-hero"},
            "square-image-1": {"url": "pool-hero"},
            "square-image-2": {"url": "bedroom"},
            "slider-images": [{"url": "pool-hero"}, {"url": "bedroom"}],
            "amenity-slider": [{"url": "pool-hero"}],
        }

        changed = create_listing_from_mcp.replace_all_image_fields(current, candidates)

        self.assertEqual(changed["thumbnail-image"]["url"], "pool-hero")
        self.assertEqual(changed["slider-images"], candidates["slider-images"])
        self.assertIsNone(changed["square-image-3"])
        self.assertIsNone(changed["square-image-5"])

    def test_image_selector_limits_bathrooms_and_surfaces_diverse_magia_views(self):
        docs = [
            {"drive_file_id": "bed-bath", "drive_name": "IMG_9127.jpg",
             "caption_category": "showroom",
             "caption": "Modern bedroom with blue accent wall and marble bathroom"},
            {"drive_file_id": "bath-1", "drive_name": "IMG_9128.jpg",
             "caption_category": "interior", "caption": "Bathroom with marble walls and vessel sink"},
            {"drive_file_id": "bath-2", "drive_name": "IMG_9129.jpg",
             "caption_category": "interior", "caption": "Bathroom with marble walls and glass shower enclosure"},
            {"drive_file_id": "bath-bedroom", "drive_name": "IMG_9130.jpg",
             "caption_category": "interior",
             "caption": "Bathroom vanity with view into bedroom with large windows"},
            {"drive_file_id": "bedroom", "drive_name": "IMG_9131.jpg",
             "caption_category": "showroom", "caption": "Bright bedroom with large windows and white furniture"},
            {"drive_file_id": "hallway", "drive_name": "IMG_9132.jpg",
             "caption_category": "interior",
             "caption": "Hallway with large mirror reflecting a bedroom and blue wall"},
            {"drive_file_id": "gym-pool", "drive_name": "IMG_9137.jpg",
             "caption_category": "amenity", "caption": "Gym with cardio equipment overlooking a pool area"},
            {"drive_file_id": "gym", "drive_name": "IMG_9138.jpg",
             "caption_category": "amenity", "caption": "Indoor gym with treadmills and weight machines"},
            {"drive_file_id": "pool-1", "drive_name": "IMG_9139.jpg",
             "caption_category": "amenity", "caption": "Swimming pool area with lounge chairs and palm trees"},
            {"drive_file_id": "pool-2", "drive_name": "IMG_9140.jpg",
             "caption_category": "amenity", "caption": "Swimming pool with lounge chairs and umbrellas at resort"},
            {"drive_file_id": "garden", "drive_name": "IMG_9141.jpg",
             "caption_category": "amenity", "caption": "Outdoor lounge seating on grassy garden area"},
            {"drive_file_id": "pool-3", "drive_name": "IMG_9142.jpg",
             "caption_category": "amenity", "caption": "Swimming pool with lounge chairs and pergola at resort"},
        ]

        selected = create_listing_from_mcp.select_image_documents(docs)
        ids = [doc["drive_file_id"] for doc in selected]

        self.assertLessEqual(len(ids), 8)
        self.assertIn("pool-1", ids)
        self.assertIn("garden", ids)
        self.assertIn("bedroom", ids)
        self.assertEqual(sum("bathroom" in doc["caption"].casefold()
                             and create_listing_from_mcp.catalog.classifier.gallery_image_assessment(doc)["scene"] == "bathroom"
                             for doc in selected), 1)

    def test_existing_image_repair_preserves_populated_slots(self):
        current = {
            "thumbnail-image": {"url": "thumb"},
            "square-image-2": {"url": "square-2"},
            "slider-images": [{"url": str(i)} for i in range(4)],
        }
        candidates = {
            "thumbnail-image": {"url": "new-thumb"},
            "square-image-1": {"url": "square-1"},
            "square-image-2": {"url": "new-square-2"},
            "slider-images": [{"url": str(i)} for i in range(6)],
        }

        changed = create_listing_from_mcp.merge_missing_image_fields(current, candidates)

        self.assertNotIn("thumbnail-image", changed)
        self.assertEqual(changed["square-image-1"]["url"], "square-1")
        self.assertEqual(changed["slider-images"], candidates["slider-images"])

    def test_documentation_payload_contains_required_file_reference(self):
        payload = sync_webflow_price_docs.build_documentation_item_payload(
            {"name": "Alto Mare"},
            {"price-list-url": {
                "fileId": "asset-1", "url": "https://cdn.example/asset-1.pdf",
            }},
        )

        self.assertEqual(payload["name"], "Alto Mare - Documentation")
        self.assertEqual(payload["slug"], "alto-mare-documentation")
        self.assertEqual(payload["price-list-url"], {
            "fileId": "asset-1", "url": "https://cdn.example/asset-1.pdf",
        })
        self.assertIsNone(payload["developer-profile-url"])

    def test_documentation_payload_carries_all_supported_document_types(self):
        refs = {
            field: {"fileId": f"{field}-id", "url": f"https://cdn.example/{field}"}
            for field in sync_webflow_price_docs.DOCUMENT_FIELDS
        }

        payload = sync_webflow_price_docs.build_documentation_item_payload(
            {"name": "Alpha"}, refs,
        )

        self.assertEqual(
            {field for field in sync_webflow_price_docs.DOCUMENT_FIELDS
             if payload[field]},
             set(sync_webflow_price_docs.DOCUMENT_FIELDS),
        )

    def test_documentation_name_matching_ignores_spacing(self):
        self.assertTrue(
            complete_listing_from_mcp._documentation_name_matches(
                "Deja Vu - Documentation", "DejaVu",
            )
        )

    def test_documentation_update_uses_collection_level_items_shape(self):
        self.assertEqual(
            sync_webflow_price_docs._update_items_payload(
                "item-1", {"brochure-url": {"fileId": "asset-1"}},
            ),
            {"items": [{
                "id": "item-1",
                "fieldData": {"brochure-url": {"fileId": "asset-1"}},
            }]},
        )

    def test_oversized_pdf_uses_cached_derivative(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.pdf"
            source.write_bytes(b"%PDF-" + b"x" * sync_webflow_price_docs.WEBFLOW_DOCUMENT_MAX_BYTES)
            cache_dir = Path(tmp) / "cache"
            cached = cache_dir / "source-md5.pdf"
            cached.parent.mkdir()
            cached.write_bytes(b"compressed")
            document = {
                "path": str(source), "md5": "source-md5",
                "mime_type": "application/pdf",
            }
            with mock.patch.object(
                sync_webflow_price_docs, "UPLOAD_CACHE_DIR", cache_dir,
            ), mock.patch(
                "mcp_server.compressor.compress_pdf_to_limit",
                return_value=cached,
            ) as compress:
                path, mime = sync_webflow_price_docs._prepare_upload(document)

        self.assertEqual(path, cached)
        self.assertEqual(mime, "application/pdf")
        compress.assert_not_called()

    def test_readback_state_rejects_skipped_file(self):
        with self.assertRaisesRegex(RuntimeError, "brochure-url"):
            sync_webflow_price_docs._state_refs_from_readback(
                {"brochure-url": None},
                {"brochure-url": {"doc_name": "brochure.pdf", "md5": "hash"}},
            )

    def test_document_selection_uses_newest_local_source_per_field(self):
        from mcp_server import catalog

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            documents = []
            for doc_type, field in sync_webflow_price_docs.DOCUMENT_FIELD_BY_TYPE.items():
                path = root / f"{doc_type}.pdf"
                path.write_bytes(doc_type.encode("utf-8"))
                documents.append({
                    "doc_type": doc_type,
                    "drive_name": f"{doc_type}.pdf",
                    "local_path": str(path),
                    "drive_file_id": doc_type,
                    "modified_time": "2026-01-01T00:00:00Z",
                })

            old_price = root / "old-price.pdf"
            new_price = root / "new-price.pdf"
            old_price.write_bytes(b"old")
            new_price.write_bytes(b"new")
            documents.extend([
                {"doc_type": "price_list", "drive_name": "old-price.pdf",
                 "local_path": str(old_price), "drive_file_id": "old-price",
                 "modified_time": "2025-01-01T00:00:00Z"},
                {"doc_type": "price_list", "drive_name": "new-price.pdf",
                 "local_path": str(new_price), "drive_file_id": "new-price",
                 "modified_time": "2026-02-01T00:00:00Z"},
                {"doc_type": "developer_profile", "drive_name": "wrong.pdf",
                 "local_path": str(new_price), "drive_file_id": "wrong",
                 "relevance": "mismatch", "modified_time": "2026-03-01T00:00:00Z"},
            ])

            with mock.patch.object(catalog, "effective_document_type",
                                   side_effect=lambda _slug, doc: doc["doc_type"]):
                selected = sync_webflow_price_docs._selected_documents(
                    "alpha", documents, None,
                )

        self.assertEqual(
            set(selected), set(sync_webflow_price_docs.DOCUMENT_FIELDS),
        )
        self.assertEqual(selected["price-list-url"]["doc_name"], "new-price.pdf")
        self.assertNotEqual(
            selected["developer-profile-url"]["doc_name"], "wrong.pdf",
        )

    def test_documentation_state_migrates_price_only_shape(self):
        state = sync_webflow_price_docs._state_document_refs({
            "md5": "hash", "file_id": "asset", "url": "https://cdn.example/file",
        })

        self.assertEqual(state, {
            "price-list-url": {
                "md5": "hash", "file_id": "asset",
                "url": "https://cdn.example/file",
            },
        })

    def test_reference_fields_cover_all_property_listing_template_relations(self):
        dev = {"location": "Playa del Carmen", "property_type": "Condo"}
        with mock.patch.dict(create_listing_from_mcp.os.environ, {
            "WEBFLOW_CITIES_COLLECTION_ID": "cities",
            "WEBFLOW_PROPERTY_TYPES_COLLECTION_ID": "types",
            "WEBFLOW_LISTING_TYPES_COLLECTION_ID": "listing-types",
            "WEBFLOW_BEDROOMS_COLLECTION_ID": "bedrooms",
        }, clear=False), \
             mock.patch.object(create_listing_from_mcp, "_resolve_ref",
                               side_effect=["city-1", "type-1", "listing-1"]), \
             mock.patch.object(
                 create_listing_from_mcp.ws,
                 "get_webflow_item_ids_by_field_list",
                 return_value=["bed-1", "bed-2"],
             ):
            refs = create_listing_from_mcp.resolve_reference_fields(
                dev,
                [{"price_1_bed": 100}, {"price_2_bed": 200}],
                object(),
            )

        self.assertEqual(refs, {
            "city-2": "city-1",
            "available-property-types": ["type-1"],
            "listing-type": "listing-1",
            "bedrooms": ["bed-1", "bed-2"],
        })

    def test_reference_fields_fall_back_to_live_taxonomy_aliases(self):
        dev = {"location": "Tulum Country", "property_type": "Casas"}
        with mock.patch.dict(create_listing_from_mcp.os.environ, {
            "WEBFLOW_CITIES_COLLECTION_ID": "cities",
            "WEBFLOW_PROPERTY_TYPES_COLLECTION_ID": "types",
            "WEBFLOW_LISTING_TYPES_COLLECTION_ID": "listing-types",
        }, clear=False), \
             mock.patch.object(
                 create_listing_from_mcp,
                 "_resolve_ref",
                 side_effect=[None, "city-1", None, "type-1", "listing-1"],
             ):
            refs = create_listing_from_mcp.resolve_reference_fields(dev, [], object())

        self.assertEqual(refs, {
            "city-2": "city-1",
            "available-property-types": ["type-1"],
            "listing-type": "listing-1",
        })

    def test_brochure_dimensions_fill_surface_and_bedroom_fields_without_price_rows(self):
        fields = create_listing_from_mcp.build_core_listing_fields(
            {"slug": "magia-102g", "name": "Magia 102G"},
            {
                "size_m2_min": 118.0,
                "size_m2_max": 118.0,
                "bedrooms_min": 2,
                "bedrooms_max": 3,
                "unit_types": "2 Bedrooms (convertible to 3)",
            },
            [],
        )
        self.assertEqual(fields["size-m2-min-2"], 118.0)
        self.assertEqual(fields["size-m2-max-2"], 118.0)
        self.assertEqual(fields["bedrooms-min"], 2)
        self.assertEqual(fields["bedrooms-max"], 3)

    def test_reviewed_property_facts_override_typology_rows_everywhere(self):
        fields = create_listing_from_mcp.build_core_listing_fields(
            {"slug": "playacar-villa", "name": "Playacar Villa",
             "property_type": "Villa", "location": "Playa del Carmen"},
            {
                "description": "Old brochure claims 360 m² built and 5 bathrooms.",
                "size_m2_min": 350, "size_m2_max": 350,
                "lot_area_m2_min": 500, "lot_area_m2_max": 500,
                "bedrooms_min": 5, "bedrooms_max": 5,
                "bathrooms": 4.5,
            },
            [{"price_1_bed": 1000, "size_m2_min": 50, "size_m2_max": 75}],
        )

        self.assertEqual(fields["size-m2-min-2"], 350)
        self.assertEqual(fields["size-m2-max-2"], 350)
        self.assertEqual(fields["bedrooms-min"], 5)
        self.assertEqual(fields["bedrooms-max"], 5)
        self.assertIn("350 m² built", fields["meta-description-2"])
        self.assertIn("500 m² lot", fields["meta-description-2"])
        self.assertIn("4.5-bath", fields["meta-description-2"])
        self.assertNotIn("360", fields["meta-description-2"])
        self.assertNotIn("5 bathrooms", fields["meta-description-2"])
        self.assertIn("5-Bed Villa in Playa del Carmen", fields["seo-title-2"])
        self.assertLessEqual(len(fields["seo-title-2"]), 60)
        json_ld = json.loads(fields["json-ld-data-9"])
        self.assertNotIn("360", json_ld["description"])
        properties = {item["name"]: item["value"] for item in json_ld["additionalProperty"]}
        self.assertEqual(properties["Built area"], "350")
        self.assertEqual(properties["Lot area"], "500")
        self.assertEqual(properties["Bathrooms"], "4.5")

    def test_existing_listing_clears_managed_dimensions_when_sources_no_longer_support_them(self):
        fields = create_listing_from_mcp.build_core_listing_fields(
            {"slug": "alpha", "name": "Alpha", "property_type": "Condo"},
            {}, [], source_documents=[], clear_missing=True,
        )
        for key in (
            "size-m2-min-2", "size-m2-max-2", "bedrooms-min", "bedrooms-max",
            "default-price-min", "default-price-max", "amenities-search-field",
        ):
            self.assertIn(key, fields)
            self.assertIsNone(fields[key])

    def test_brochure_bedroom_references_fill_when_price_sqm_is_empty(self):
        dev = {"location": "Playa del Carmen", "property_type": "Condo"}
        with mock.patch.dict(create_listing_from_mcp.os.environ, {
            "WEBFLOW_CITIES_COLLECTION_ID": "cities",
            "WEBFLOW_PROPERTY_TYPES_COLLECTION_ID": "types",
            "WEBFLOW_LISTING_TYPES_COLLECTION_ID": "listing-types",
            "WEBFLOW_BEDROOMS_COLLECTION_ID": "bedrooms",
        }, clear=False), \
             mock.patch.object(create_listing_from_mcp, "_resolve_ref",
                               side_effect=["city-1", "type-1", "listing-1"]), \
             mock.patch.object(
                 create_listing_from_mcp.ws,
                 "get_webflow_item_ids_by_field_list",
                 return_value=["bed-2", "bed-3"],
             ) as get_bedrooms:
            refs = create_listing_from_mcp.resolve_reference_fields(
                dev, [], object(),
                structured={
                    "unit_types": "2 Bedrooms (convertible to 3)",
                    "bedrooms_min": 2,
                    "bedrooms_max": 3,
                },
            )
        get_bedrooms.assert_called_once_with("bedrooms", "name", ["2", "3"], mock.ANY)
        self.assertEqual(refs["bedrooms"], ["bed-2", "bed-3"])

    def test_reference_fields_preserve_resale_listing_type(self):
        with mock.patch.dict(create_listing_from_mcp.os.environ, {
            "WEBFLOW_CITIES_COLLECTION_ID": "cities",
            "WEBFLOW_PROPERTY_TYPES_COLLECTION_ID": "types",
            "WEBFLOW_LISTING_TYPES_COLLECTION_ID": "listing-types",
        }, clear=False), \
             mock.patch.object(create_listing_from_mcp, "_resolve_ref",
                               side_effect=["city-1", "type-1", "resale-1"]):
            refs = create_listing_from_mcp.resolve_reference_fields(
                {"location": "Playa del Carmen", "property_type": "Villa", "status": "Resale"},
                [], object(),
            )
        self.assertEqual(refs["listing-type"], "resale-1")

    def test_marketer_is_not_written_as_developer(self):
        marketer_only = create_listing_from_mcp.build_core_listing_fields(
            {"slug": "alpha", "zone": "Centro", "marketer": "THE AGENCY"},
            {}, [],
        )
        self.assertNotIn("developer", marketer_only)

        with_developer = create_listing_from_mcp.build_core_listing_fields(
            {"slug": "alpha", "developer": "IN-CAP",
             "marketer": "THE AGENCY"},
            {}, [],
        )
        self.assertEqual(with_developer["developer"], "IN-CAP")

    def test_generated_sections_do_not_inject_marketer_as_developer(self):
        prompts = []

        def fake_llm(prompt, max_tokens=1024, json_mode=False):
            prompts.append(prompt)
            if json_mode:
                return ('{"wellness_and_recreation_html":"<p>Wellness</p>",'
                        '"services_and_comfort_html":"<p>Services</p>",'
                        '"social_and_entertainment_html":"<p>Social</p>"}')
            return "<p>Section</p>"

        with mock.patch.object(create_listing_from_mcp, "_llm", side_effect=fake_llm):
            create_listing_from_mcp.generate_html_sections(
                {"name": "Alpha", "marketer": "THE AGENCY"},
                {"amenities": ["pool"], "description": "A development"},
            )

        self.assertNotIn("THE AGENCY", "\n".join(prompts))

    def test_resale_overview_stays_property_focused_and_uses_neutral_locality_context(self):
        prompts = []

        def fake_llm(prompt, max_tokens=1024, json_mode=False):
            prompts.append(prompt)
            if json_mode:
                return ('{"wellness_and_recreation_html":"<p>Wellness</p>",'
                        '"services_and_comfort_html":"<p>Services</p>",'
                        '"social_and_entertainment_html":"<p>Social</p>"}')
            return "<p>Section</p>"

        with mock.patch.object(create_listing_from_mcp, "_llm", side_effect=fake_llm), \
             mock.patch.object(create_listing_from_mcp.db, "get_documents", return_value=[]), \
             mock.patch.object(
                 create_listing_from_mcp, "descriptive_locality_context",
                 return_value=(
                     "Gonzalo Guerrero is a residential neighborhood near the beach and Quinta Avenida. "
                     "Its streets connect the town's central area with the coastal corridor."
                 ),
             ):
            sections = create_listing_from_mcp.generate_html_sections(
                {"name": "Magia 102G", "property_type": "Condo",
                 "location": "Playa del Carmen", "status": "Resale"},
                {"listing_type": "Resale", "amenities": [], "size_m2_min": 118,
                 "size_m2_max": 118, "bedrooms_min": 2, "bedrooms_max": 3,
                 "description": (
                     "A 118 m² apartment with 2 bedrooms convertible to 3, 2 bathrooms, "
                     "a 9.8 m² balcony and 10 m² storage."
                 )},
            )

        introduction = sections["introduction_html"]
        self.assertIn("2 bedrooms convertible to 3", introduction)
        self.assertIn("Gonzalo Guerrero", introduction)
        self.assertNotIn("city brief", introduction.casefold())
        self.assertNotIn("investment", introduction.casefold())
        self.assertNotIn("rental", introduction.casefold())
        self.assertNotIn("price", introduction.casefold())
        self.assertNotIn("tourism", introduction.casefold())
        # The overview falls back before the LLM when too few facts are available,
        # so this path only calls the vision and amenities writers.
        self.assertEqual(len(prompts), 2)

    def test_descriptive_locality_context_filters_market_and_investment_claims(self):
        research = {
            "city_name": "Tulum",
            "neighborhood_analysis": {
                "Region 15": (
                    "Region 15 is a planned residential zone with medium-density zoning. "
                    "The residential area has lower prices than Aldea Zama. "
                    "It is an affordable entry point with lower prices and growing rental demand. "
                    "However, infrastructure is still being built out, and services can vary by street."
                ),
            },
        }
        with mock.patch.object(
            create_listing_from_mcp.Path, "read_text", return_value=json.dumps(research),
        ):
            context = create_listing_from_mcp.descriptive_locality_context({
                "location": "Tulum", "zone": "Region 15",
            })

        self.assertIn("planned residential zone", context)
        self.assertIn("services can vary by street", context)
        self.assertNotIn("However", context)
        self.assertNotIn("entry point", context)
        self.assertNotIn("lower prices", context)
        self.assertNotIn("rental demand", context)

    def test_overview_keeps_only_source_verified_amenities_without_repeating_pdf_copy(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            source_path = Path(temp_dir) / "specs.txt"
            source_path.write_text(
                "Fully furnished and equipped. Unit For Sale, turnkey ready.",
                encoding="utf-8",
            )
            document = {
                "drive_name": "Specs.pdf", "doc_type": "technical_specs",
                "text_path": str(source_path), "publicly_shareable": 1,
            }
            with mock.patch.object(
                create_listing_from_mcp.db, "get_documents", return_value=[document],
            ), mock.patch.object(
                create_listing_from_mcp.catalog, "effective_document_type",
                return_value="technical_specs",
            ), mock.patch.object(
                create_listing_from_mcp, "descriptive_locality_context", return_value="",
            ), mock.patch.object(
                create_listing_from_mcp, "_llm", return_value=None,
            ):
                overview = create_listing_from_mcp.source_grounded_listing_introduction(
                    {"slug": "unit", "name": "Unit", "property_type": "Condo"},
                    {"description": "A fully furnished 1-bedroom condo.",
                     "amenities": ["furnished", "spa"]},
                    listing_type="Resale",
                )

        self.assertIn("A fully furnished and equipped 1-bedroom condo.", overview)
        self.assertNotIn("Source-documented amenities", overview)
        self.assertNotRegex(overview.casefold(), r"\bspa\b")

    def test_overview_removes_investment_claims_but_keeps_property_description(self):
        overview = create_listing_from_mcp.property_overview_description(
            "A furnished 1-bedroom condo with 68 m². This is an investment opportunity "
            "with strong rental demand and appreciation. Unit for sale (G1) is the "
            "ground-floor condo, turnkey ready."
        )

        self.assertIn("A furnished 1-bedroom condo with 68 m².", overview)
        self.assertIn("Unit (G1) is the ground-floor condo, turnkey ready.", overview)
        self.assertNotIn("investment", overview.casefold())
        self.assertNotIn("rental", overview.casefold())
        self.assertNotIn("appreciation", overview.casefold())
        self.assertNotIn("for sale", overview.casefold())

    def test_overview_adds_source_facts_without_repeating_description(self):
        source = (
            "Unit For Sale: G1\n"
            "Floor: Ground Floor\n"
            "Square Feet: 732 sq ft\n"
            "Total Units in Project: 30\n"
            "Fully furnished and equipped.\n"
            "Ground floor has easy access and an indoor-outdoor connection.\n"
            "The beach and town are 5 minutes away. Ready for immediate use."
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            source_path = Path(temp_dir) / "specs.txt"
            source_path.write_text(source, encoding="utf-8")
            document = {
                "drive_name": "Specs.pdf", "doc_type": "technical_specs",
                "text_path": str(source_path), "publicly_shareable": 1,
            }
            with mock.patch.object(
                create_listing_from_mcp.db, "get_documents", return_value=[document],
            ), mock.patch.object(
                create_listing_from_mcp.catalog, "effective_document_type",
                return_value="technical_specs",
            ), mock.patch.object(
                create_listing_from_mcp, "descriptive_locality_context", return_value="",
            ), mock.patch.object(
                create_listing_from_mcp, "_llm", return_value=None,
            ):
                overview = create_listing_from_mcp.source_grounded_listing_introduction(
                    {"slug": "unit", "name": "Unit G1", "property_type": "Condo"},
                    {
                        "description": (
                            "A 30-unit development. Ground-floor unit G1 has 1 bedroom, "
                            "1 bathroom and 68 m² of interior space, fully furnished "
                            "and turnkey ready."
                        ),
                        "amenities": ["furnished", "spa"],
                    },
                    listing_type="Resale",
                )

        self.assertIn("68 m² (732 sq ft)", overview)
        self.assertIn("fully furnished, equipped, and turnkey ready", overview)
        self.assertIn("easy access and an indoor–outdoor connection", overview)
        self.assertIn("beach and town are described as minutes away", overview)
        self.assertNotIn("immediate use", overview.casefold())
        self.assertNotIn("Development size", overview)
        self.assertNotRegex(overview.casefold(), r"\bspa\b")

    def test_overview_uses_llm_copy_and_replaces_the_fact_list_with_source_values(self):
        source = (
            "Unit For Sale: G1\n"
            "Floor: Ground Floor\n"
            "Square Feet: 732 sq ft\n"
            "Total Units in Project: 30\n"
            "Fully furnished and equipped.\n"
            "HOA: $2,515 MXN per Month\n"
            "The beach and town are 5 minutes away. Ready for immediate use."
        )
        generated = (
            "<h2>AAK G1 at Aak Condo Tulum</h2>"
            "<p>G1 is a ground-floor one-bedroom condo at Aak Condo Tulum, a 30-unit "
            "development in Region 15, Tulum. The unit has 68 m² of interior space "
            "and is fully furnished and equipped.</p>"
            "<h3>Unit and layout</h3>"
            "<p>The ground-floor layout has direct access and an indoor-outdoor "
            "connection. The unit is turnkey ready for immediate use. The interior "
            "is arranged as a single bedroom and a single bathroom, with the living "
            "space oriented toward the outdoor area. The finishes and furniture are "
            "included in the delivery.</p>"
            "<h3>Development and amenities</h3>"
            "<p>Aak Condo Tulum is a 30-unit development with a jungle setting. "
            "The development scale keeps the residential setting low-density and "
            "places the unit within a small community. No shared amenities are "
            "documented for the development. The monthly HOA fee is MXN 2,515.</p>"
            "<h3>Property facts</h3><ul><li>stale fact</li></ul>"
            "<h3>Location</h3><p>Region 15 is a planned residential zone minutes "
            "from the beach and town.</p>"
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            source_path = Path(temp_dir) / "specs.txt"
            source_path.write_text(source, encoding="utf-8")
            document = {
                "drive_name": "Specs.pdf", "doc_type": "technical_specs",
                "text_path": str(source_path), "publicly_shareable": 1,
            }
            prompts = []

            def fake_llm(prompt, max_tokens=1024, json_mode=False):
                prompts.append(prompt)
                return generated

            with mock.patch.object(
                create_listing_from_mcp.db, "get_documents", return_value=[document],
            ), mock.patch.object(
                create_listing_from_mcp.catalog, "effective_document_type",
                return_value="technical_specs",
            ), mock.patch.object(
                create_listing_from_mcp, "descriptive_locality_context",
                return_value="Region 15 is a planned residential zone.",
            ), mock.patch.object(
                create_listing_from_mcp, "_llm", side_effect=fake_llm,
            ):
                overview = create_listing_from_mcp.source_grounded_listing_introduction(
                    {"slug": "unit", "name": "AAK G1", "property_type": "Condo",
                     "location": "Tulum", "zone": "Region 15", "status": "Resale"},
                    {
                        "description": "A 30-unit development.",
                        "amenities": ["furnished"],
                        "bedrooms_max": 1, "bathrooms": 1,
                        "size_m2_max": 68, "total_units": 30,
                        "operating_costs": [{
                            "type": "hoa", "amount": 2515, "currency": "MXN",
                            "period": "month",
                        }],
                    },
                    listing_type="Resale",
                )

        self.assertIn("G1 at Aak Condo Tulum", overview)
        self.assertIn("interior space", overview)
        self.assertIn("No shared amenities are documented", overview)
        self.assertIn("Interior area:", overview)
        self.assertIn("68 m² (732 sq ft)", overview)
        self.assertIn("HOA:", overview)
        self.assertIn("MXN 2,515 per month", overview)
        self.assertNotIn("stale fact", overview)
        self.assertNotIn("investment", overview.casefold())
        self.assertNotIn("rental", overview.casefold())
        self.assertNotIn("price", overview.casefold())
        self.assertTrue(prompts)
        self.assertIn("Do not mention list price", prompts[0])
        self.assertIn("Property facts", prompts[0])

    def test_overview_rejects_llm_copy_with_investment_language(self):
        source = (
            "Unit For Sale: G1\nFloor: Ground Floor\nSquare Feet: 732 sq ft\n"
            "Fully furnished and equipped. HOA: $2,515 MXN per Month."
        )
        generated = (
            "<h2>AAK G1</h2>"
            "<p>G1 is a ground-floor condo with 68 m² of interior space and a "
            "strong investment opportunity with rental demand and appreciation.</p>"
            "<h3>Unit and layout</h3><p>Fully furnished and equipped.</p>"
            "<h3>Development and amenities</h3><p>HOA MXN 2,515 per month.</p>"
            "<h3>Location</h3><p>Region 15, minutes from the beach and town.</p>"
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            source_path = Path(temp_dir) / "specs.txt"
            source_path.write_text(source, encoding="utf-8")
            document = {
                "drive_name": "Specs.pdf", "doc_type": "technical_specs",
                "text_path": str(source_path), "publicly_shareable": 1,
            }
            with mock.patch.object(
                create_listing_from_mcp.db, "get_documents", return_value=[document],
            ), mock.patch.object(
                create_listing_from_mcp.catalog, "effective_document_type",
                return_value="technical_specs",
            ), mock.patch.object(
                create_listing_from_mcp, "descriptive_locality_context", return_value="",
            ), mock.patch.object(
                create_listing_from_mcp, "_llm", return_value=generated,
            ):
                overview = create_listing_from_mcp.source_grounded_listing_introduction(
                    {"slug": "unit", "name": "Unit G1", "property_type": "Condo",
                     "status": "Resale"},
                    {
                        "description": "A fully furnished 1-bedroom condo.",
                        "amenities": ["furnished"],
                        "bedrooms_max": 1, "bathrooms": 1,
                        "size_m2_max": 68,
                    },
                    listing_type="Resale",
                )

        self.assertIn("Unit G1 Overview", overview)
        self.assertNotIn("investment", overview.casefold())
        self.assertNotIn("rental", overview.casefold())
        self.assertNotIn("appreciation", overview.casefold())

    def test_generated_html_converts_markdown_bold(self):
        self.assertEqual(
            create_listing_from_mcp._wrap_html(
                "A **bold fact** for investors.", "Introduction",
            ),
            "A <strong>bold fact</strong> for investors.",
        )

    def test_existing_plain_description_is_detected_as_legacy_html_fallback(self):
        self.assertTrue(
            create_listing_from_mcp._is_description_fallback(
                "<p>Beh K&amp;#x27;eech is in Tulum.</p>",
                "Beh K'eech is in Tulum.",
            )
        )
        self.assertFalse(
            create_listing_from_mcp._is_description_fallback(
                "<p><strong>Beh Keech</strong> is positioned for buyers.</p>",
                "Beh Keech is in Tulum.",
            )
        )
        self.assertEqual(
            complete_listing_from_mcp._wrap(
                "A **bold fact** for investors.", "Investment Thesis",
            ),
            "A <strong>bold fact</strong> for investors.",
        )

    def test_prices_payload_falls_back_to_development_price_range(self):
        payload = complete_listing_from_mcp.build_prices_item_payload(
            {"name": "Alpha", "price_range": "2,000,000 - 3,000,000 MXN"},
            {},
        )

        self.assertEqual(
            payload["q-price-usd-min"],
            round(complete_listing_from_mcp.cur.convert(2_000_000, "MXN", "USD")),
        )
        self.assertEqual(
            payload["q-price-usd-max"],
            round(complete_listing_from_mcp.cur.convert(3_000_000, "MXN", "USD")),
        )
        self.assertFalse(
            complete_listing_from_mcp.prices_item_write_body(payload)["isDraft"]
        )

    def test_supporting_prices_collection_is_published_independently(self):
        response = mock.Mock(status_code=200)
        with mock.patch.object(
            complete_listing_from_mcp.requests, "post", return_value=response,
        ) as post:
            complete_listing_from_mcp.publish_collection_items(
                "prices", ["price-1"],
            )

        post.assert_called_once_with(
            f"{complete_listing_from_mcp.API_BASE}/collections/prices/items/publish",
            headers=mock.ANY, json={"itemIds": ["price-1"]}, timeout=30,
        )

    def test_size_only_backfill_preserves_existing_price_values(self):
        table = (
            "| Unit | Construction m2 | Price |\n"
            "|---|---:|---:|\n"
            "| A | 68 | $2,000,000 |\n"
            "| B | 92 | $3,000,000 |\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            text_path = Path(tmp) / "prices.txt"
            text_path.write_text(table, encoding="utf-8")
            doc = {"doc_type": "price_list", "drive_file_id": "fid",
                   "text_path": str(text_path), "md5": "md5"}
            row = {"currency": "MXN", "studio": 73500,
                   **{column: None for column in backfill_price_sqm.db.PRICE_SQM_COLUMNS
                      if column != "studio"}}
            with mock.patch.object(backfill_price_sqm.db, "get_documents",
                                   return_value=[doc]), \
                 mock.patch.object(backfill_price_sqm.db, "get_price_sqm",
                                   return_value=row), \
                 mock.patch.object(backfill_price_sqm.price_sqm, "store_price_sqm") as store, \
                 mock.patch.object(backfill_price_sqm.price_sqm, "capture_history") as history:
                count = backfill_price_sqm.backfill_sizes_dev(
                    {"slug": "alpha", "name": "Alpha"},
                )

        self.assertEqual(count, 1)
        data = store.call_args.args[2]
        self.assertEqual(data["price_per_sqm"]["studio"], 73500)
        self.assertEqual(data["size_m2_min"], 68)
        self.assertEqual(data["size_m2_max"], 92)
        history.assert_called_once()

    def test_investment_analysis_delegates_to_investment_brief(self):
        brief = complete_listing_from_mcp.rc._gib
        generated = {
            "html": "<div>thesis</div>",
            "summary_html": "<div>summary</div>",
            "rating": "Strategic Asset",
            "rating_score": 82,
            "developer_name": "Verified Developer",
            "developer_details": {"name": "Verified Developer"},
            "delivery_date": "June 2027",
        }

        with mock.patch.object(
            brief, "generate_investment_brief", return_value=generated,
        ) as generate:
            result = complete_listing_from_mcp.rc.investment_analysis(
                "Alpha", "Tulum", "Condo", "$100,000 USD", 100000,
                "2 Bedroom", [], "Description", None, "June 2027",
                psqm_rows=[], surface_m2=360, bedrooms=5, listing_type="Resale",
                investment_metrics=[{"metric": "gross_yield", "value": "5.2%",
                                     "source_quote": "Source-reported gross yield 5.2%."}],
                total_units=33,
                 total_units_source="features 33 units",
                 completed_projects=["Chukum-Nah"],
                 developer_experience_years=7,
                 developer_profile_paths=["profile-a", "profile-b"],
             )

        generate.assert_called_once()
        payload = generate.call_args.args[0]
        self.assertEqual(payload["development_name"], "Alpha")
        self.assertEqual(payload["unit_prices"][0]["total_m2"], 360)
        self.assertEqual(payload["unit_prices"][0]["bedrooms"], 5)
        self.assertEqual(payload["listing_type"], "Resale")
        self.assertEqual(payload["investment_metrics"][0]["value"], "5.2%")
        self.assertNotIn("availability", payload["unit_prices"][0])
        self.assertTrue(payload["unit_prices"][0]["_representative_typology"])
        self.assertEqual(payload["unit_prices"][0]["_pricing_source"], "price_range")
        self.assertEqual(payload["total_units"], 33)
        self.assertEqual(payload["completed_projects"], ["Chukum-Nah"])
        self.assertEqual(payload["developer_experience_years"], 7)
        self.assertEqual(payload["developer_profile_url"], "profile-a")
        self.assertEqual(payload["developer_profile_urls"], ["profile-a", "profile-b"])
        self.assertEqual(result["investment_thesis_html"], "<div>thesis</div>")
        self.assertEqual(result["verified_developer_name"], "Verified Developer")
        self.assertEqual(brief.GEMINI_SEARCH_MODEL,
                         complete_listing_from_mcp.rc.mcp_config.GEMINI_SEARCH_MODEL)

    def test_investment_writer_city_research_register_is_compacted_but_preserved(self):
        brief = complete_listing_from_mcp.rc._gib
        sources = [
            {
                "title": f"Research {index}", "publisher": "Publisher",
                "published_at": "2026-10-01", "source_quality": "Search grounding",
                "relevance_note": f"Fact {index}",
                "public_url": f"https://grounding.example/{index}/" + ("x" * 500),
            }
            for index in range(43)
        ]
        with mock.patch.object(
            brief, "_mcp_original_load_city_research",
            return_value={"city_name": "Tulum", "sources": sources},
        ):
            compacted = complete_listing_from_mcp.rc._compact_city_research("Tulum")

        self.assertEqual(len(compacted["sources"]), 8)
        self.assertEqual(len(compacted["sources_full"]), 43)
        self.assertNotIn("public_url", compacted["sources"][0])
        self.assertEqual(compacted["sources_full"][0]["public_url"], sources[0]["public_url"])

    def test_long_investment_brief_uses_local_json_validation_not_provider_json_mode(self):
        brief = complete_listing_from_mcp.rc._gib
        with mock.patch.object(
            brief, "_mcp_original_call_deepseek_text", return_value="{}",
        ) as call:
            brief.call_deepseek_text(
                "TEMPLATE FOR ANALYSIS_HTML", max_tokens=8000, json_mode=True,
            )
            brief.call_deepseek_text(
                "Extract this developer profile as JSON", max_tokens=1000,
                json_mode=True,
            )

        self.assertFalse(call.call_args_list[0].kwargs["json_mode"])
        self.assertTrue(call.call_args_list[1].kwargs["json_mode"])

    def test_investment_analysis_does_not_invent_typology_when_surface_is_missing(self):
        with mock.patch.object(
            complete_listing_from_mcp.rc._gib,
            "generate_investment_brief",
            return_value={"html": "", "summary_html": "", "metadata": {}},
        ) as generate:
            result = complete_listing_from_mcp.rc.investment_analysis(
                "Alpha", "Tulum", "Villa", "$1,250,000 USD", 1250000,
                "5-Bedroom Villa", [], "Source description", None, "Immediate",
                psqm_rows=[], listing_type="Resale",
            )
        generate.assert_called_once()
        self.assertEqual(generate.call_args.args[0]["unit_prices"], [])
        self.assertNotIn("6-8%", result["investment_thesis_html"])

    def test_source_roi_metrics_are_reported_without_generating_additional_returns(self):
        metrics = [{"metric": "gross_yield", "value": "5.2%",
                    "source_quote": "Owner scenario: gross yield 5.2%.",
                    "source_document": "investment facts.pdf"}]
        with mock.patch.object(
            complete_listing_from_mcp.rc._gib, "generate_investment_brief",
        ) as generate:
            result = complete_listing_from_mcp.rc.investment_analysis(
                "Villa", "Playa del Carmen", "Villa", "$1,250,000 USD", 1250000,
                "5-Bedroom Villa", [], "Source description", None, "Immediate",
                psqm_rows=[], surface_m2=350, lot_area_m2=500,
                bedrooms=5, listing_type="Resale", investment_metrics=metrics,
                allow_market_estimate=False,
            )
        generate.assert_not_called()
        self.assertTrue(result["source_only"])
        self.assertIn("5.2%", result["investment_thesis_html"])
        self.assertIn("source quote", result["investment_thesis_html"])

    def test_documented_hoa_costs_are_rendered_verbatim_not_reestimated(self):
        rendered = complete_listing_from_mcp.rc.documented_operating_costs_html([
            {"type": "hoa_fee", "amount": 380, "currency": "USD",
             "period": "year", "approximate": True,
             "source_document": "brochure.pdf", "source_quote": "HOA USD 380/yr"},
        ])
        self.assertIn("USD 380 per year", rendered)
        self.assertIn("HOA USD 380/yr", rendered)
        self.assertIn("approximate", rendered)
        self.assertNotIn("800", rendered)

    def test_legacy_investment_calculator_is_suppressed_without_explicit_opt_in(self):
        self.assertEqual(
            complete_listing_from_mcp.rc.create_investment_calculator_html(
                [{"name": "Villa", "starting_price_usd": 1_250_000}], None,
            ),
            "",
        )

    def test_source_only_asset_summary_lists_bathrooms_and_garage(self):
        result = complete_listing_from_mcp.rc.source_only_investment_analysis(
            "Villa", "Playa del Carmen", "Villa", "$1,250,000 USD", 1_250_000,
            "5-Bedroom Villa", "Verified details", None,
            surface_m2=350, lot_area_m2=500, bedrooms=5,
            bathrooms=4.5, garage_spaces=4, operating_costs=[],
        )
        self.assertIn("Bathrooms: 4.5", result["investment_thesis_html"])
        self.assertIn("Garage spaces: 4", result["investment_thesis_html"])

    def test_inventory_context_uses_total_units_and_bedroom_types(self):
        brief = complete_listing_from_mcp.rc._gib
        context = brief.parse_inventory_data({
            "total_units": 33,
            "unit_prices": [
                {"bedrooms": 1, "total_m2": 65,
                 "_representative_typology": True},
                {"bedrooms": 2, "total_m2": 90,
                 "_representative_typology": True},
            ],
        })

        self.assertIn("33 total units", context)
        self.assertIn("1 Bed", context)
        self.assertIn("2 Bed", context)
        self.assertNotIn("Available Inventory", context)
        self.assertNotIn("2x", context)
        self.assertIn("not a count of available units", context)

    def test_legacy_unit_rows_are_not_reported_as_current_inventory(self):
        brief = complete_listing_from_mcp.rc._gib
        context = brief.parse_inventory_data({
            "unit_prices": [{
                "availability": "available", "bedrooms": 2,
                "total_m2": 90,
            }],
        })

        self.assertNotIn("Available Inventory", context)
        self.assertNotIn("2x", context)
        self.assertEqual(context, "Detailed inventory data unavailable.")

    def test_source_claim_guard_corrects_track_record_and_scarcity_copy(self):
        brief = complete_listing_from_mcp.rc._gib
        html = (
            '<div class="report-container">'
            '<div><strong>Risk:</strong> High execution risk due to an '
            'unverified developer with no completed projects.</div>'
            '<li><strong>Scarcity Factor:</strong> Only two units available.</li>'
            '</div>'
        )

        sanitized, changed = brief._sanitize_contradictory_source_claims(
            html,
            {"name": "Namus", "completed_projects": []},
            "The 5th project of Namus features 33 units.",
            33,
            True,
        )

        self.assertTrue(changed)
        self.assertIn("Namus", sanitized)
        self.assertIn("fifth project", sanitized)
        self.assertIn("33 total units", sanitized)
        self.assertNotIn("no completed projects", sanitized.lower())
        self.assertNotIn("only two units", sanitized.lower())

    def test_reused_text_writers_use_mcp_provider_configuration(self):
        rc = complete_listing_from_mcp.rc
        with mock.patch.object(
            rc.mcp_extractor, "chat_completion", return_value=("answer", "stop")
        ) as completion:
            result = rc._mcp_text_completion("prompt", max_tokens=128)

        self.assertEqual(result, "answer")
        kwargs = completion.call_args.kwargs
        self.assertEqual(kwargs["model"], rc.mcp_config.TEXT_MODEL_ACTUAL)
        self.assertEqual(kwargs["api_key"], rc.mcp_config.TEXT_API_KEY)
        self.assertEqual(kwargs["base_url"], rc.mcp_config.TEXT_BASE_URL)
        self.assertEqual(kwargs["max_tokens"], 128)

    def test_brief_generation_uses_gemini_google_search_grounding(self):
        brief = complete_listing_from_mcp.rc._gib
        search_response_text = json.dumps({
            "developer_name": "Known Developer",
            "developer_summary": "No official source verified.",
            "years_of_experience": 0,
            "completed_projects": [],
            "market_context": "unavailable",
            "rental_context": "unavailable",
            "sources": [{
                "url": "https://www.gob.mx/market-context",
                "source_type": "government",
                "supports": "A dated government market context fact.",
            }],
        })
        writer_response_text = json.dumps({
            "analysis_html": (
                '<div class="report-container"><h3>Analyst Verdict</h3><p>Thesis</p>'
                '<strong>Bull Case:</strong><p>Bull case.</p>'
                '<strong>Bear Case:</strong><p>Bear case.</p>'
                '<h3>Valuation &amp; Yield Logic</h3>'
                '<li><strong>Entry Basis:</strong> Evidence needed.</li>'
                '<li><strong>Rental Demand:</strong> Evidence needed.</li>'
                '<li><strong>Asset Differentiation:</strong> Asset facts.</li>'
                '<h4>Location Maturity</h4><h4>Developer Profile &amp; Status</h4>'
                '<p>Status: June 2027</p><h4>Diligence Gaps</h4><p>Verification items.</p></div>'
            ),
            "executive_summary_html": (
                "<div><strong>Asset Profile</strong><strong>Financial Logic</strong>"
                "<strong>Location Alpha</strong><strong>Risk Assessment</strong></div>"
            ),
            "metadata": {
                "rating_tier": "Fair",
                "alpha_score": 81,
                "delivery_date_display": "June 2027",
                "developer_name_final": "Known Developer",
            },
        })

        class _Models:
            def __init__(self):
                self.calls = []

            def generate_content(self, **kwargs):
                self.calls.append(kwargs)
                return SimpleNamespace(text=search_response_text)

        client = SimpleNamespace(models=_Models())
        search_tool = object()
        search_config = object()
        with mock.patch.object(brief, "GEMINI_API_KEY", "test-key"), \
             mock.patch.object(brief, "get_gemini_client", return_value=client), \
             mock.patch.object(brief, "call_deepseek_text", return_value=writer_response_text) as writer, \
             mock.patch.object(brief, "analyze_developer_from_url", side_effect=[
                 {"name": "Known Developer", "reputation_summary": "Tulum builder",
                  "years_of_experience": 9, "completed_projects": ["Project One"]},
                 {"name": "Known Developer", "reputation_summary": "CDMX builder",
                  "years_of_experience": 12, "completed_projects": ["Project Two"]},
             ]) as profile_analysis, \
             mock.patch.object(brief.types, "GoogleSearch", return_value=object()) as search, \
             mock.patch.object(brief.types, "Tool", return_value=search_tool) as tool, \
             mock.patch.object(
                 brief, "_grounding_urls",
                 return_value={"https://gob.mx/market-context"},
             ), \
             mock.patch.object(brief.types, "GenerateContentConfig",
                               return_value=search_config) as config:
            result = brief.generate_investment_brief({
                "development_name": "Alpha",
                "city": "Tulum",
                "listing_type": "DEVELOPMENT",
                "delivery_status_text": "June 2027",
                "delivery_date": "June 2027",
                "price_usd_min": 100000,
                "price_usd_range_display": "$100,000 USD",
                "unit_prices": [{
                    "availability": "available",
                    "pricing_options": [{"price": 100000}],
                    "currency": "USD",
                    "total_m2": 50,
                    "bedrooms": 2,
                }],
                "location_features": ["La Veleta"],
                 "developer_name": "Known Developer",
                 "developer_profile_urls": ["profile-a", "profile-b"],
                 "visual_intelligence_summary": {},
                "inventory_analysis_summary": "",
            })

        search.assert_called_once_with()
        tool.assert_called_once_with(google_search=search.return_value)
        config.assert_called_once_with(
            tools=[search_tool], temperature=0.0,
            max_output_tokens=brief.GEMINI_SEARCH_MAX_OUTPUT_TOKENS,
            response_mime_type="text/plain",
        )
        self.assertEqual(client.models.calls[0]["model"], brief.GEMINI_SEARCH_MODEL)
        self.assertEqual(client.models.calls[0]["config"], search_config)
        self.assertIn("Use Google Search", client.models.calls[0]["contents"])
        self.assertIn("direct official primary source", client.models.calls[0]["contents"])
        self.assertIn("Reddit", client.models.calls[0]["contents"])
        self.assertIn("research_sources", writer.call_args.args[0])
        self.assertIn("Do not call a", writer.call_args.args[0])
        self.assertEqual(len(client.models.calls), 1)
        self.assertEqual(
            profile_analysis.call_args_list,
            [mock.call("profile-a"), mock.call("profile-b")],
        )
        self.assertIn("Project One", writer.call_args.args[0])
        self.assertIn("Project Two", writer.call_args.args[0])
        self.assertIn("Thesis", result["html"])
        self.assertIn("width: 100%; max-width: none;", result["html"])
        self.assertEqual(result["rating_score"], 81)

    def test_listing_type_detection_reads_canonical_nested_status(self):
        brief = complete_listing_from_mcp.rc._gib

        self.assertEqual(
            brief.detect_listing_type({"development": {"status": "Resale"}}),
            "RESALE",
        )
        self.assertEqual(
            brief.detect_listing_type({"development": {"status": "Presale"}}),
            "PRESALE",
        )
        self.assertEqual(
            brief.detect_listing_type({
                "listing_type": "DEVELOPMENT",
                "development": {"status": "Resale"},
            }),
            "RESALE",
        )
        self.assertEqual(
            brief.detect_listing_type({"listing_type": "Pre-sale"}),
            "PRESALE",
        )
        self.assertEqual(brief.detect_listing_type({}), "UNKNOWN")

    def test_market_language_rejects_unsupported_price_and_income_verdicts(self):
        brief = complete_listing_from_mcp.rc._gib
        markup = (
            "<div><p>The 118 m² layout has parking and storage. The asking price is "
            "within a plausible range for the area, but matched sales were not provided.</p>"
            "<p>The features could justify a premium. The unit could serve as a stable "
            "income-generating asset if rental demand is strong.</p>"
            "<p>Those amenities are attractive, but they are not useful to this listing, "
            "driving future appreciation.</p>"
            "<p>The amenities enhance the living experience but are not useful in the market.</p>"
            "<p>The layout is potentially supporting a premium rental rate.</p>"
            "<p>The buyer may justify a rental premium for this unit if it is well managed.</p></div>"
            "<p>The building's amenities enhance the living experience, but these are standard "
            "features in the market and do not imply a premium without comparable evidence.</p>"
            "<p>The location near the beach supports strong buyer interest.</p>"
            "<p>These features are documented and should be evaluated for buyer fit, not assumed "
            "to be rare or unique.</p>"
            "<p>The investment case could serve as a solid core holding.</p>"
            "<p>The unit may attract stable rental demand.</p>"
            "<p>Magia presents a compelling resale opportunity. The entry price is a market data point.</p>"
            "<p>The unit's features are potentially differentiating it from smaller units in the area. "
            "However, this is a buyer-fit mechanism, not a claim of differentiation or uniqueness.</p>"
            "<p>These features could support rental positioning, though a rate premium is unverified "
            "if the market holds.</p>"
            "<p>The asset's potential is real if due diligence is satisfactory.</p>"
            "<p>The investment logic relies on the unit's size and features, with potential for "
            "stable occupancy if the condominium is well-managed.</p>"
            "<p>The softening market could impact exit liquidity, but the unit's location and "
            "features may mitigate this.</p>"
            "<p>These features serve a specific buyer segment, not a broad market.</p>"
            "<p>The unit may appeal to buyer segment if the condominium is maintained.</p>"
            "<p>The spacious layout, private balcony, storage, and two parking spaces are "
            "differentiators for families or long-term renters.</p>"
            "<p>The location supports strong rental and resale demand.</p>"
            "<p>These features are practical but not useful; they serve a buyer segment that values space.</p>"
        )

        cleaned = brief._finalize_asset_language(
            markup, "$2,703 USD/m². Relative value requires matched comparable evidence.",
        )

        self.assertIn("118 m² layout has parking and storage", cleaned)
        self.assertIn("Matched resale comparables are needed", cleaned)
        self.assertNotIn("within a plausible range", cleaned)
        self.assertNotIn("justify a premium", cleaned)
        self.assertNotIn("stable income-generating asset", cleaned)
        self.assertNotIn("not useful to this listing", cleaned)
        self.assertNotIn("not useful in the market", cleaned)
        self.assertIn("their effect on rent or resale pricing is unverified", cleaned)
        self.assertNotIn("driving future appreciation", cleaned)
        self.assertNotIn("premium rental rate", cleaned)
        self.assertNotIn("justify a rental premium", cleaned)
        self.assertNotIn("standard features in the market", cleaned)
        self.assertIn("their relative effect requires comparison with similar listings", cleaned)
        self.assertNotIn("supports strong buyer interest", cleaned)
        self.assertIn("may broaden potential buyer fit", cleaned)
        self.assertIn("Documented features may broaden buyer fit", cleaned)
        self.assertNotIn("assessed on buyer utility or useful", cleaned)
        self.assertNotIn("solid core holding", cleaned)
        self.assertIn("unit-level occupancy and ADR remain unverified", cleaned)
        self.assertNotIn("compelling resale opportunity", cleaned)
        self.assertIn("asking-price basis", cleaned)
        self.assertIn("relative advantage requires matched listings", cleaned)
        self.assertIn("premium remains unverified without unit-level comparables", cleaned)
        self.assertIn("the case remains conditional", cleaned)
        self.assertNotIn("potential for stable occupancy", cleaned)
        self.assertIn("occupancy and net returns require unit-level rental evidence", cleaned)
        self.assertIn("effect of this unit's location and features is unverified", cleaned)
        self.assertIn("may suit buyers seeking additional space", cleaned)
        self.assertIn("may appeal to a defined buyer segment", cleaned)
        self.assertNotIn("are differentiators for families", cleaned)
        self.assertIn("may appeal to families", cleaned)
        self.assertNotIn("supports strong rental and resale demand", cleaned)
        self.assertIn("unit-level rental performance and resale comparables are unverified", cleaned)
        self.assertNotIn("practical but not useful", cleaned)
        self.assertIn("comparable listings are needed to assess relative appeal", cleaned)
        self.assertIn("Rental use remains a scenario to evaluate", cleaned)

    def test_asset_language_drops_unmatched_price_verdict_without_erasing_features(self):
        brief = complete_listing_from_mcp.rc._gib
        markup = (
            "<div><p>The 118 m² layout includes parking and storage. "
            "The asking price is within a plausible range for the area, but no matched comparables were supplied.</p>"
            "<p>It could attract a premium from owner-occupiers.</p></div>"
        )

        cleaned = brief._finalize_asset_language(
            markup, "$2,703 USD/m². Relative value requires matched comparable evidence.",
        )

        self.assertIn("118 m² layout includes parking and storage", cleaned)
        self.assertIn("Matched resale comparables are needed", cleaned)
        self.assertIn("may appeal to owner-occupiers", cleaned)
        self.assertNotIn("within a plausible range", cleaned)
        self.assertNotIn("attract a premium", cleaned)

    def test_brief_skips_writer_when_search_returns_no_grounded_source(self):
        brief = complete_listing_from_mcp.rc._gib
        empty_research = json.dumps({"sources": []})

        class _Models:
            def generate_content(self, **kwargs):
                return SimpleNamespace(text=empty_research)

        with mock.patch.object(brief, "GEMINI_API_KEY", "test-key"), \
             mock.patch.object(
                 brief, "get_gemini_client",
                 return_value=SimpleNamespace(models=_Models()),
             ), mock.patch.object(brief, "_grounding_urls", return_value=set()), \
             mock.patch.object(brief, "analyze_developer_from_url", return_value=None), \
              mock.patch.object(brief, "load_city_research", return_value={}), \
              mock.patch.object(brief, "call_deepseek_text") as writer:
            result = brief.generate_investment_brief({
                "development_name": "Unverified listing",
                "city": "Playa del Carmen",
                "listing_type": "Resale",
            })

        self.assertIsNone(result)
        writer.assert_not_called()

    def test_incomplete_writer_json_gets_one_full_template_completion_pass(self):
        brief = complete_listing_from_mcp.rc._gib
        search_payload = json.dumps({"sources": []})

        class _Models:
            def generate_content(self, **kwargs):
                return SimpleNamespace(text=search_payload)

        partial = json.dumps({
            "analysis_html": '<div class="report-container"><p>Short draft</p></div>',
            "executive_summary_html": "<p>Short summary</p>",
            "metadata": {"rating_tier": "Conditional", "alpha_score": None},
        })
        complete = self._valid_brief_response("RESALE")
        with mock.patch.object(brief, "GEMINI_API_KEY", "test-key"), \
             mock.patch.object(
                 brief, "get_gemini_client",
                 return_value=SimpleNamespace(models=_Models()),
             ), mock.patch.object(brief, "_grounding_urls", return_value=set()), \
             mock.patch.object(
                 brief, "load_city_research",
                 return_value={"city_name": "Playa del Carmen", "generated_at": "2026-10-05"},
             ), mock.patch.object(brief, "analyze_developer_from_url", return_value=None), \
             mock.patch.object(brief, "call_deepseek_text", side_effect=[partial, complete]) as writer:
            result = brief.generate_investment_brief({
                "development_name": "Magia 102G", "city": "Playa del Carmen",
                "listing_type": "Resale", "project_description": "118 m2 condo",
            })

        self.assertEqual(writer.call_count, 2)
        self.assertIn("Bull Case", result["html"])
        self.assertIn("Bear Case", result["html"])
        self.assertIn("Asset Condition", result["html"])

    def test_final_brief_writer_retries_truncated_json_with_more_tokens(self):
        brief = complete_listing_from_mcp.rc._gib
        extractor = complete_listing_from_mcp.mcp_extractor
        attempts = []

        def fake_completion(**kwargs):
            attempts.append(kwargs["max_tokens"])
            if len(attempts) == 1:
                return '{"analysis_html":', "length"
            return '{"analysis_html":"ok"}', "stop"

        with mock.patch.object(complete_listing_from_mcp.config,
                               "TEXT_API_KEY", "test-key"), \
             mock.patch.object(extractor, "chat_completion",
                               side_effect=fake_completion):
            result = brief.call_deepseek_text(
                "prompt", max_tokens=64, json_mode=True,
            )

        self.assertEqual(attempts, [64, 128])
        self.assertEqual(json.loads(result), {"analysis_html": "ok"})

    def test_local_city_research_enables_resale_analysis_without_search(self):
        brief = complete_listing_from_mcp.rc._gib
        context = {
            "city_name": "Playa del Carmen",
            "generated_at": "2026-10-05T11:51:39Z",
            "neighborhood_analysis": {
                "Gonzalo Guerrero": "A consolidated area near the beach and Quinta Avenida."
            },
            "deep_market_context": "Tourism and population growth coexist with softer sales and prices.",
        }
        self.assertIn("Gonzalo Guerrero", context["neighborhood_analysis"])
        evidence = {"data": {}, "sources": [], "official_sources": [], "grounding_urls": set()}
        output = self._valid_brief_response("RESALE")
        with mock.patch.object(brief, "_search_investment_evidence", return_value=evidence), \
             mock.patch.object(brief, "load_city_research", return_value=context), \
             mock.patch.object(brief, "call_deepseek_text", return_value=output) as writer:
            result = brief.generate_investment_brief({"development_name": "Magia",
                "city": "Playa del Carmen", "listing_type": "Resale",
                "location_features": ["Gonzalo Guerrero"]})
        self.assertIsNotNone(result)
        prompt = writer.call_args.args[0]
        self.assertIn(context["neighborhood_analysis"]["Gonzalo Guerrero"], prompt)
        self.assertIn("Bull Case:", prompt)
        self.assertIn("Bear Case:", prompt)
        self.assertNotIn("Ready for Title Transfer", prompt)
        self.assertNotIn("13.25%", prompt)

    def test_numeric_returns_are_filtered_without_destroying_qualitative_thesis(self):
        brief = complete_listing_from_mcp.rc._gib
        markup = "<p>Flexible layout broadens buyer fit.</p><li>Expected yield 8%.</li>"
        cleaned = brief._sanitize_unbacked_returns(markup, [])
        self.assertIn("Flexible layout", cleaned)
        self.assertNotIn("8%", cleaned)
        self.assertIn("5.2%", brief._sanitize_unbacked_returns(
            "<li>Source-reported yield 5.2%.</li>",
            [{"value": "5.2%", "source_quote": "Owner yield 5.2%"}]))

    def test_unsupported_return_sentence_is_dropped_without_losing_analysis(self):
        brief = complete_listing_from_mcp.rc._gib
        markup = (
            '<li><span>💰</span><div><strong>Financial Logic</strong> '
            "Centro rents are supported by year-round tourism. "
            "The asset yields 9.4% net. "
            "HOA costs are documented.</div></li>"
        )
        cleaned = brief._sanitize_unbacked_returns(markup, [])
        self.assertNotIn("9.4%", cleaned)
        self.assertIn("Centro rents are supported by year-round tourism.", cleaned)
        self.assertIn("HOA costs are documented.", cleaned)
        self.assertEqual(cleaned.count("Financial Logic"), 1)

    def test_entry_basis_and_inventory_wording_preserve_panel_styles(self):
        brief = complete_listing_from_mcp.rc._gib
        markup = ('<div style="background: #f0fdf4"><strong>Bull Case:</strong>'
                  ' Two parking spaces are rare in this zone.</div>'
                  '<ul><li style="color: #1e40af"><strong>Entry Basis:</strong>'
                  '[Use price; do not assign Value/Fair/Premium.]</li></ul>')
        cleaned = brief._finalize_asset_language(markup, '$2,703 USD/m².')
        self.assertNotIn('rare', cleaned)
        self.assertNotIn('do not assign', cleaned)
        self.assertNotIn('[Use', cleaned)
        self.assertIn('$2,703 USD/m².', cleaned)
        self.assertIn('background: #f0fdf4', cleaned)
        self.assertIn('color: #1e40af', cleaned)
        self.assertIn('Two parking spaces', cleaned)

    def test_presale_keeps_original_memo_and_summary_styling(self):
        brief = complete_listing_from_mcp.rc._gib
        evidence = dict(data={}, sources=[], official_sources=[], grounding_urls=set())
        with mock.patch.object(brief, '_search_investment_evidence', return_value=evidence), \
             mock.patch.object(brief, 'load_city_research', return_value={'city_name': 'Tulum'}), \
             mock.patch.object(
                 brief, 'call_deepseek_text',
                 return_value=self._valid_brief_response("PRESALE"),
             ) as writer:
            brief.generate_investment_brief({'development_name': 'Presale',
                'city': 'Tulum', 'listing_type': 'Presale', 'delivery_date': 'June 2027'})
        prompt = writer.call_args.args[0]
        for original_style in ('border-bottom: 2px solid #cbd5e1',
                'background: #f8fafc; padding: 20px; border-radius: 8px',
                'grid-template-columns: 1fr 1fr; gap: 20px',
                'background: #eff6ff', 'border: 1px solid #fcd34d',
                'border-left: 4px solid #ff6314; padding-left: 18px'):
            self.assertIn(original_style, prompt)
        self.assertIn('Developer Profile & Status', prompt)
        self.assertIn("supplied delivery date 'June 2027'", prompt)
        self.assertNotIn('Ready for Title Transfer', prompt)

    def test_unverified_adverse_claims_are_removed_but_good_analysis_remains(self):
        brief = complete_listing_from_mcp.rc._gib
        html = (
            '<div class="report-container">'
            '<p>Entry pricing is attractive for a completed asset in this zone.</p>'
            '<p>Documented post-delivery mismanagement by Podio Capital left residents locked out of common areas.</p>'
            '<div><strong>Risk:</strong> This creates a toxic operational environment.</div>'
            '</div>'
        )

        sanitized, changed = brief._sanitize_unverified_adverse_claims(html, [])

        self.assertTrue(changed)
        self.assertIn("Entry pricing is attractive", sanitized)
        self.assertIn("No official primary source verified", sanitized)
        self.assertNotIn("mismanagement", sanitized.lower())
        self.assertNotIn("locked out", sanitized.lower())
        self.assertNotIn("toxic operational", sanitized.lower())

    def test_each_adverse_element_needs_matching_source_support(self):
        brief = complete_listing_from_mcp.rc._gib
        html = (
            '<div class="report-container">'
            '<p>An official notice supports the documented mismanagement finding.</p>'
            '<p>Residents were locked out of common areas.</p>'
            '</div>'
        )

        sanitized, changed = brief._sanitize_unverified_adverse_claims(
            html, [{"supports": "Official notice supports mismanagement."}],
        )

        self.assertTrue(changed)
        self.assertIn("documented mismanagement", sanitized)
        self.assertNotIn("locked out of common areas", sanitized)

    def test_adverse_claim_requires_a_grounded_official_source(self):
        brief = complete_listing_from_mcp.rc._gib
        url = "https://records.example.gov/hoa/notice"
        grounded = {url}
        records = [{
            "url": url,
            "source_type": "government",
            "supports": "Official notice confirms the HOA lockout dispute",
        }]

        self.assertEqual(
            brief._official_sources(records, grounded, adverse=True),
            [{
                "url": url,
                "source_type": "government",
                "supports": "Official notice confirms the HOA lockout dispute",
            }],
        )
        self.assertEqual(brief._official_sources(records, set(), adverse=True), [])
        self.assertEqual(
            brief._official_sources(
                [{**records[0], "url": "https://www.reddit.com/r/realestate/comments/1"}],
                {"https://reddit.com/r/realestate/comments/1"},
                adverse=True,
            ),
            [],
        )

    def test_local_developer_profile_uses_mcp_text_route(self):
        brief = complete_listing_from_mcp.rc._gib
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(complete_listing_from_mcp.mcp_extractor,
                               "extract_text_fitz", return_value="Developer profile text"), \
             mock.patch.object(brief, "call_deepseek_text", return_value=json.dumps({
                 "name": "Verified Developer",
                 "reputation_summary": "Track record",
                 "years_of_experience": 12,
                 "completed_projects": ["Project One"],
             })) as writer:
            profile_path = Path(tmp) / "developer.pdf"
            profile_path.write_bytes(b"pdf bytes")
            result = brief.analyze_developer_from_url(str(profile_path))

        writer.assert_called_once()
        self.assertIn("Developer profile text", writer.call_args.args[0])
        self.assertEqual(result["name"], "Verified Developer")

    def test_pinned_developer_profiles_are_all_selected_for_the_thesis(self):
        with tempfile.TemporaryDirectory() as tmp:
            older = Path(tmp) / "older.pdf"
            newer = Path(tmp) / "newer.pdf"
            older.write_bytes(b"older")
            newer.write_bytes(b"newer")
            sources = complete_listing_from_mcp._developer_profile_sources(
                "alpha", [
                    {"doc_type": "developer_profile", "local_path": str(older),
                     "modified_time": "2025-01-01", "relevance": "developer"},
                    {"doc_type": "developer_profile", "local_path": str(newer),
                     "modified_time": "2026-01-01", "relevance": "developer"},
                ],
            )

        self.assertEqual(sources, [str(newer), str(older)])

    def test_source_only_analysis_reflects_resale_classification_without_claiming_returns(self):
        result = complete_listing_from_mcp.rc.source_only_investment_analysis(
            "Magia 102G", "Playa del Carmen", "Condo", "$319,000 USD",
            319000, "2 Bedrooms", "118 m² apartment ready for use", "Inmediata",
            surface_m2=118, lot_area_m2=None, bedrooms=2,
            operating_costs=[], listing_type="Resale",
            listing_type_source_quote="Departamento en Venta en Condominio Magia",
            listing_type_supporting_quote="Unidad lista para uso habitacional",
        )

        self.assertTrue(result["source_only"])
        self.assertEqual(result["rating"], "Source facts only")
        self.assertIsNone(result["rating_score"])
        self.assertIn("Resale / existing-unit listing", result["investment_thesis_html"])
        self.assertIn("Departamento en Venta", result["investment_thesis_html"])
        self.assertIn("not a market comparison", result["investment_thesis_html"])
        self.assertNotIn("project rejection", result["investment_thesis_html"].casefold())


    def test_search_project_entries_accept_objects_not_only_strings(self):
        brief = complete_listing_from_mcp.rc._gib
        self.assertEqual(
            brief._project_names(
                [{"name": "Project A"}, {"project": "Project B"}, "Project C", {}]
            ),
            ["Project A", "Project B", "Project C"],
        )

    def test_nested_template_panel_keeps_required_section_label(self):
        brief = complete_listing_from_mcp.rc._gib
        html = (
            '<li><span>💰</span><div><strong>Financial Logic</strong> '
            "The annual return is 8%.</div></li>"
        )
        rendered = brief._sanitize_unbacked_returns(html, [])
        self.assertIn("Financial Logic", rendered)
        self.assertNotIn("8%", rendered)


if __name__ == "__main__":
    unittest.main()
