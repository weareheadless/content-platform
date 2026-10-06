# -*- coding: utf-8 -*-
"""Tests for the local MCP admin location workflow."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from web import admin  # noqa: E402


class AdminPageTest(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(admin.app)
        admin._GOOGLE_SEARCH_CACHE.clear()

    def test_location_page_renders(self):
        dev = {
            "slug": "demo", "name": "Demo", "location": "Tulum",
            "zone": "Region 15", "gmaps_lat": None, "gmaps_lng": None,
            "gmaps_formatted_address": None, "gmaps_updated_at": None,
            "drive_url": None,
        }
        with mock.patch.object(admin.db, "get_development", return_value=dev), \
             mock.patch.object(admin.db, "get_documents", return_value=[]), \
             mock.patch.object(admin.catalog, "_build_structured", return_value={}):
            response = self.client.get("/dev/demo")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Demo", response.text)
        self.assertIn("Save location to MCP", response.text)

    def test_dashboard_renders_catalog_state(self):
        dev = {
            "slug": "demo", "name": "Demo", "location": "Tulum",
            "lifecycle_state": "active", "data_state": "current",
            "drive_folder_id": "folder",
        }
        with mock.patch.object(admin.db, "list_developments", return_value=[dev]), \
             mock.patch.object(admin.db, "list_review_cases", return_value=[]), \
             mock.patch.object(admin.db, "list_jobs", return_value=[]), \
             mock.patch.object(admin.db, "get_drive_scan_state", return_value={"source_health": "healthy"}):
            response = self.client.get("/catalog-maintenance")
        self.assertEqual(response.status_code, 200)
        self.assertIn("What can ship?", response.text)
        self.assertIn("Ready now", response.text)
        self.assertIn("Needs action", response.text)

    def test_dashboard_shows_inline_fix_actions(self):
        dev = {
            "slug": "demo", "name": "Demo", "location": "Tulum",
            "lifecycle_state": "active", "data_state": "absent",
            "gmaps_lat": None, "gmaps_lng": None,
        }
        validation_result = {
            "checks": {"price_or_description": False, "amenities": False},
        }
        with mock.patch.object(admin.db, "list_developments", return_value=[dev]), \
             mock.patch.object(admin.db, "list_review_cases", return_value=[]), \
             mock.patch.object(admin.db, "list_jobs", return_value=[]), \
             mock.patch.object(admin.db, "get_drive_scan_state", return_value={}), \
             mock.patch.object(admin.db, "get_documents", return_value=[]), \
             mock.patch.object(admin.db, "list_drive_mappings", return_value=[]), \
             mock.patch.object(admin.db, "get_webflow_link", return_value=None), \
             mock.patch.object(admin.catalog, "_build_structured", return_value={}), \
             mock.patch.object(admin.validation, "validate_development", return_value=validation_result):
            response = self.client.get("/catalog-maintenance")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Connect Drive", response.text)
        self.assertIn("Set location", response.text)
        self.assertNotIn("Link Webflow", response.text)
        self.assertIn("/dev/demo?return_to=%2Foperations#drive", response.text)

    def test_dashboard_shows_sync_button_when_ready(self):
        dev = {
            "slug": "demo", "name": "Demo", "location": "Tulum",
            "lifecycle_state": "active", "data_state": "current",
            "gmaps_lat": 20.21, "gmaps_lng": -87.46,
            "gmaps_formatted_address": "Tulum",
        }
        mapping = {
            "id": 1, "is_current": True, "mapping_state": "verified",
            "folder_kind": "development_root",
        }
        link = {"link_state": "verified", "last_sync_status": None}
        validation_result = {
            "checks": {"price_or_description": True, "amenities": True},
        }
        with mock.patch.object(admin.db, "list_developments", return_value=[dev]), \
             mock.patch.object(admin.db, "list_review_cases", return_value=[]), \
             mock.patch.object(admin.db, "list_jobs", return_value=[]), \
             mock.patch.object(admin.db, "get_drive_scan_state", return_value={"source_health": "healthy"}), \
             mock.patch.object(admin.db, "get_documents", return_value=[{"id": 1}]), \
             mock.patch.object(admin.db, "list_drive_mappings", return_value=[mapping]), \
             mock.patch.object(admin.db, "get_webflow_link", return_value=link), \
             mock.patch.object(admin.catalog, "_build_structured", return_value={}), \
             mock.patch.object(admin.validation, "validate_development", return_value=validation_result):
            response = self.client.get("/catalog-maintenance")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Run full pipeline", response.text)
        self.assertIn('action="/dev/demo/sync"', response.text)

    def test_dashboard_uses_operations_publication_action_and_keeps_queue_context(self):
        dev = {
            "slug": "demo", "name": "Demo", "location": "Tulum",
            "lifecycle_state": "active", "data_state": "current",
            "gmaps_lat": 20.21, "gmaps_lng": -87.46,
        }
        mapping = {
            "id": 1, "is_current": True, "mapping_state": "verified",
            "folder_kind": "development_root",
        }
        validation_result = {
            "checks": {"price_or_description": True, "amenities": True},
        }
        with mock.patch.object(admin.db, "list_developments", return_value=[dev]), \
             mock.patch.object(admin.db, "list_review_cases", return_value=[]), \
             mock.patch.object(admin.db, "list_jobs", return_value=[]), \
             mock.patch.object(admin.db, "list_pipeline_states", return_value={
                 "total": 1,
                 "rows": [{
                     "dev_slug": "demo",
                     "publication_action": {"state": "ready", "label": "Publish listing"},
                 }],
             }), \
             mock.patch.object(admin.db, "get_drive_scan_state", return_value={"source_health": "healthy"}), \
             mock.patch.object(admin.db, "get_documents", return_value=[{"id": 1}]), \
             mock.patch.object(admin.db, "list_drive_mappings", return_value=[mapping]), \
             mock.patch.object(admin.db, "get_webflow_link", return_value=None), \
             mock.patch.object(admin.catalog, "_build_structured", return_value={}), \
             mock.patch.object(admin.validation, "validate_development", return_value=validation_result), \
             mock.patch.object(admin.webflow_service, "property_configured", return_value=False):
            response = self.client.get("/catalog-maintenance", params={"q": "Demo", "view": "ready"})

        self.assertEqual(response.status_code, 200)
        self.assertIn("Publish listing", response.text)
        self.assertIn('name="return_to" value="/catalog-maintenance?q=Demo&amp;view=ready"', response.text)
        self.assertIn('action="/dashboard/property-listings/publish"', response.text)
        self.assertNotIn("Quick actions", response.text)

    def test_dashboard_shows_property_duplicate_remap(self):
        dev = {
            "slug": "demo", "name": "Demo", "location": "Tulum",
            "lifecycle_state": "active", "data_state": "current",
            "gmaps_lat": 20.21, "gmaps_lng": -87.46,
        }
        mapping = {
            "id": 1, "is_current": True, "mapping_state": "verified",
            "folder_kind": "development_root",
        }
        validation_result = {
            "checks": {"price_or_description": True, "amenities": True},
        }
        review = {
            "status": "ok", "current": None,
            "candidates": [{
                "item_id": "property-1", "name": "Demo Homes",
                "slug": "demo-homes-tulum", "location": "Tulum",
                "match_reason": "same normalized name; same location: Tulum",
                "confidence": "high", "score": 0.99,
                "is_current": False, "linked_to_dev_slug": None,
                "linked_to_dev_name": None,
            }],
        }
        with mock.patch.object(admin.db, "list_developments", return_value=[dev]), \
             mock.patch.object(admin.db, "list_review_cases", return_value=[]), \
             mock.patch.object(admin.db, "list_jobs", return_value=[]), \
             mock.patch.object(admin.db, "get_drive_scan_state", return_value={"source_health": "healthy"}), \
             mock.patch.object(admin.db, "get_documents", return_value=[{"id": 1}]), \
             mock.patch.object(admin.db, "list_drive_mappings", return_value=[mapping]), \
             mock.patch.object(admin.db, "get_webflow_link", return_value=None), \
             mock.patch.object(admin.catalog, "_build_structured", return_value={}), \
             mock.patch.object(admin.validation, "validate_development", return_value=validation_result), \
             mock.patch.object(admin.webflow_service, "property_configured", return_value=True), \
             mock.patch.object(admin.webflow_service, "_fetch_property_items", return_value=[]), \
             mock.patch.object(admin.db, "list_webflow_links", return_value=[]), \
             mock.patch.object(admin.webflow_service, "property_listing_match_data", return_value=review):
            response = self.client.get("/catalog-maintenance")

        self.assertEqual(response.status_code, 200)
        self.assertIn("Potential duplicate", response.text)
        self.assertIn("Map candidate below", response.text)
        self.assertIn("Map to this item", response.text)
        self.assertIn("/dev/demo/property-listing/remap", response.text)
        self.assertIn("remap:demo:property-1", response.text)

    def test_dashboard_shows_create_for_ready_development_without_property_link(self):
        dev = {
            "slug": "demo", "name": "Demo", "location": "Tulum",
            "lifecycle_state": "active", "data_state": "current",
            "gmaps_lat": 20.21, "gmaps_lng": -87.46,
        }
        mapping = {
            "id": 1, "is_current": True, "mapping_state": "verified",
            "folder_kind": "development_root",
        }
        mcp_link = {"link_state": "verified", "last_sync_status": None}
        validation_result = {
            "checks": {"price_or_description": True, "amenities": True},
        }

        def link_for(dev_slug, collection_kind):
            return mcp_link if collection_kind == admin.webflow_service.MCP_COLLECTION else None

        with mock.patch.object(admin.db, "list_developments", return_value=[dev]), \
             mock.patch.object(admin.db, "list_review_cases", return_value=[]), \
             mock.patch.object(admin.db, "list_jobs", return_value=[]), \
             mock.patch.object(admin.db, "get_drive_scan_state", return_value={"source_health": "healthy"}), \
             mock.patch.object(admin.db, "get_documents", return_value=[{"id": 1}]), \
             mock.patch.object(admin.db, "list_drive_mappings", return_value=[mapping]), \
             mock.patch.object(admin.db, "get_webflow_link", side_effect=link_for), \
             mock.patch.object(admin.catalog, "_build_structured", return_value={}), \
             mock.patch.object(admin.validation, "validate_development", return_value=validation_result):
            response = self.client.get("/catalog-maintenance")

        self.assertEqual(response.status_code, 200)
        self.assertIn("Full pipeline will create a staged draft", response.text)
        self.assertIn("Create complete listing", response.text)
        self.assertIn('name="dev_slug" value="demo"', response.text)

    def test_dashboard_shows_active_pipeline_and_disables_duplicate_selection(self):
        dev = {
            "slug": "demo", "name": "Demo", "location": "Tulum",
            "lifecycle_state": "active", "data_state": "current",
            "gmaps_lat": 20.21, "gmaps_lng": -87.46,
        }
        mapping = {
            "id": 1, "is_current": True, "mapping_state": "verified",
            "folder_kind": "development_root",
        }
        validation_result = {
            "checks": {"price_or_description": True, "amenities": True},
        }
        pipeline_job = {
            "id": 9, "dev_slug": "demo",
            "job_type": admin.webflow_service.PROPERTY_LISTING_PIPELINE_JOB,
            "status": "running", "stage": "property_listing_create",
        }
        with mock.patch.object(admin.db, "list_developments", return_value=[dev]), \
             mock.patch.object(admin.db, "list_review_cases", return_value=[]), \
             mock.patch.object(admin.db, "list_jobs", return_value=[pipeline_job]), \
             mock.patch.object(admin.db, "get_drive_scan_state", return_value={"source_health": "healthy"}), \
             mock.patch.object(admin.db, "get_documents", return_value=[{"id": 1}]), \
             mock.patch.object(admin.db, "list_drive_mappings", return_value=[mapping]), \
             mock.patch.object(admin.db, "get_webflow_link", return_value=None), \
             mock.patch.object(admin.catalog, "_build_structured", return_value={}), \
             mock.patch.object(admin.validation, "validate_development", return_value=validation_result):
            response = self.client.get("/catalog-maintenance")

        self.assertEqual(response.status_code, 200)
        self.assertIn("Pipeline Running", response.text)
        self.assertIn("property_listing_create", response.text)
        self.assertIn("disabled", response.text)

    def test_dashboard_surfaces_source_review_instead_of_manual_verification(self):
        dev = {
            "slug": "demo", "name": "Demo", "location": "Tulum",
            "lifecycle_state": "active", "data_state": "absent",
            "gmaps_lat": 20.21, "gmaps_lng": -87.46,
        }
        mapping = {
            "id": 1, "is_current": True, "mapping_state": "proposed",
            "folder_kind": "unknown",
        }
        case = {
            "id": 9, "dev_slug": "demo", "case_type": "shared_parent",
            "summary": "Drive source needs review", "status": "open",
        }
        with mock.patch.object(admin.db, "list_developments", return_value=[dev]), \
             mock.patch.object(admin.db, "list_review_cases", return_value=[case]), \
             mock.patch.object(admin.db, "list_jobs", return_value=[]), \
             mock.patch.object(admin.db, "get_drive_scan_state", return_value={}), \
             mock.patch.object(admin.db, "get_documents", return_value=[]), \
             mock.patch.object(admin.db, "list_drive_mappings", return_value=[mapping]), \
             mock.patch.object(admin.db, "get_webflow_link", return_value=None), \
             mock.patch.object(admin.catalog, "_build_structured", return_value={}), \
             mock.patch.object(admin.validation, "validate_development", return_value={"checks": {}}):
            response = self.client.get("/catalog-maintenance")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Review source", response.text)
        self.assertIn("shared_parent", response.text)
        self.assertNotIn("Verify source", response.text)

    def test_sync_form_queues_full_property_listing_pipeline(self):
        with mock.patch.object(admin.db, "get_development", return_value={"slug": "demo"}), \
             mock.patch.object(admin.webflow_service, "property_listing_pipeline_block_reason", return_value=None), \
             mock.patch.object(
                 admin.job_service, "enqueue",
                 return_value={"id": 42, "status": "queued"},
             ) as enqueue:
            response = self.client.post("/dev/demo/sync", follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertIn("Full%20Property%20Listing%20pipeline%20queued", response.headers["location"])
        self.assertEqual(enqueue.call_args.args[:2], (
            admin.webflow_service.PROPERTY_LISTING_PIPELINE_JOB, "demo",
        ))

    def test_sync_form_blocks_incomplete_development_without_queueing(self):
        with mock.patch.object(admin.db, "get_development", return_value={"slug": "demo"}), \
             mock.patch.object(
                 admin.webflow_service, "property_listing_pipeline_block_reason",
                 return_value="no verified Drive source",
             ), \
             mock.patch.object(admin.job_service, "enqueue") as enqueue:
            response = self.client.post("/dev/demo/sync", follow_redirects=False)

        self.assertEqual(response.status_code, 303)
        self.assertIn("pipeline%20is%20blocked", response.headers["location"])
        enqueue.assert_not_called()

    def test_property_listing_remap_requires_confirmation(self):
        with mock.patch.object(admin.webflow_service, "remap_property_listing") as remap:
            response = self.client.post(
                "/dev/demo/property-listing/remap",
                data={"item_id": "property-1", "confirmation": "wrong"},
                follow_redirects=False,
            )

        self.assertEqual(response.status_code, 303)
        self.assertIn("Type%20remap%3Ademo%3Aproperty-1", response.headers["location"])
        remap.assert_not_called()

    def test_property_listing_remap_passes_explicit_takeover(self):
        with mock.patch.object(
            admin.webflow_service, "remap_property_listing",
            return_value={"status": "remapped", "reassigned_from": "akasha-homes"},
        ) as remap:
            response = self.client.post(
                "/dev/demo/property-listing/remap",
                data={
                    "item_id": "property-1",
                    "confirmation": "replace:demo:property-1",
                    "replace_existing": "1",
                },
                follow_redirects=False,
            )

        self.assertEqual(response.status_code, 303)
        self.assertIn("Property%20Listing%20reassigned", response.headers["location"])
        remap.assert_called_once_with(
            "demo", "property-1", replace=True, actor="local-admin",
        )

    def test_property_listing_decision_can_keep_candidate_separate(self):
        with mock.patch.object(
            admin.operations_service, "decide_webflow_candidate",
            return_value={"status": "excluded", "resumed_jobs": []},
        ) as decide:
            response = self.client.post(
                "/dev/demo/property-listing/decision",
                data={
                    "item_id": "property-1",
                    "decision": "distinct",
                    "confirmation": "distinct:demo:property-1",
                    "return_to": "/dashboard",
                },
                follow_redirects=False,
            )

        self.assertEqual(response.status_code, 303)
        self.assertIn("Candidate%20marked%20as%20a%20separate%20listing", response.headers["location"])
        decide.assert_called_once_with(
            "demo", "property-1", "distinct", actor="local-admin",
        )

    def test_property_listing_decision_resumes_paused_publication(self):
        with mock.patch.object(
            admin.operations_service, "decide_webflow_candidate",
            return_value={
                "status": "excluded",
                "resumed_jobs": [{"id": 19, "status": "queued"}],
            },
        ) as decide:
            response = self.client.post(
                "/dev/demo/property-listing/decision",
                data={
                    "item_id": "property-1",
                    "decision": "distinct",
                    "confirmation": "distinct:demo:property-1",
                    "return_to": "/dashboard",
                },
                follow_redirects=False,
            )

        self.assertEqual(response.status_code, 303)
        self.assertIn("publication%20resumed", response.headers["location"])
        decide.assert_called_once_with(
            "demo", "property-1", "distinct", actor="local-admin",
        )

    def test_bulk_property_listing_sync_queues_selected_slugs(self):
        with mock.patch.object(
            admin.webflow_service, "property_listing_pipeline_block_reason",
            return_value=None,
        ), mock.patch.object(
            admin.job_service, "enqueue", side_effect=[{"id": 1}, {"id": 2}],
        ) as enqueue:
            response = self.client.post(
                "/dashboard/property-listings/sync",
                content=b"dev_slug=alpha&dev_slug=beta&return_to=%2Fdashboard%3Fview%3Dready%26q%3Dalpha",
                headers={"content-type": "application/x-www-form-urlencoded"},
                follow_redirects=False,
            )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(enqueue.call_count, 2)
        self.assertEqual(
            [call.args[1] for call in enqueue.call_args_list], ["alpha", "beta"],
        )
        self.assertTrue(response.headers["location"].startswith(
            "/operations?q=alpha&mcp_state=ready&notice="
        ))
        self.assertIn("Property%20Listings%3A%202%20full%20pipeline%20jobs%20queued",
                      response.headers["location"])

    def test_quick_publish_uses_operations_publication_job(self):
        with mock.patch.object(admin, "_ops_init"), \
             mock.patch.object(
                 admin.operations_service, "publish_listing",
                 return_value={"status": "queued", "job": {"id": 42}},
             ) as publish:
            response = self.client.post(
                "/dashboard/property-listings/publish",
                content=b"dev_slug=demo&return_to=%2Fdashboard%3Fview%3Dready",
                headers={"content-type": "application/x-www-form-urlencoded"},
                follow_redirects=False,
            )

        self.assertEqual(response.status_code, 303)
        self.assertIn("/operations?mcp_state=ready&notice=Listings%3A%201%20publication%20job%20queued", response.headers["location"])
        publish.assert_called_once_with(
            "demo", confirmation="publish-listing:demo", actor="local-admin",
        )

    def test_dashboard_api_returns_state_buckets(self):
        dev = {
            "slug": "demo", "name": "Demo", "lifecycle_state": "candidate",
            "data_state": "absent",
        }
        with mock.patch.object(admin.db, "list_developments", return_value=[dev]), \
             mock.patch.object(admin.db, "list_review_cases", return_value=[]), \
             mock.patch.object(admin.db, "list_jobs", return_value=[]), \
             mock.patch.object(admin.db, "get_drive_scan_state", return_value={}):
            response = self.client.get("/api/dashboard")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["lifecycle"], {"candidate": 1})
        self.assertEqual(response.json()["health"], {"never_scanned": 1})

    def test_price_trends_api_returns_read_only_report(self):
        report = {
            "window_days": 7,
            "group_by": "location",
            "groups": [{"location": "Tulum", "delta_pct": 2.5}],
        }
        with mock.patch.object(
            admin.price_trends, "weekly_price_deltas", return_value=report,
        ) as trends:
            response = self.client.get(
                "/api/ops/price-trends",
                params={"days": 7, "group_by": "location", "unit_type": "1_bed"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["price_trends"], report)
        trends.assert_called_once_with(
            days=7, as_of=None, group_by="location", unit_type="1_bed",
            currency=None, min_observations=1,
        )

    def test_invalid_location_is_rejected_without_write(self):
        dev = {"slug": "demo", "name": "Demo", "gmaps_lat": None, "gmaps_lng": None}
        with mock.patch.object(admin.db, "get_development", return_value=dev), \
             mock.patch.object(admin.db, "set_development_gmaps") as save:
            response = self.client.post(
                "/dev/demo/location",
                data={"latitude": "91", "longitude": "-87"},
                follow_redirects=False,
            )
        self.assertEqual(response.status_code, 303)
        self.assertIn("Latitude%20must%20be%20between", response.headers["location"])
        save.assert_not_called()

    def test_valid_location_is_saved(self):
        dev = {"slug": "demo", "name": "Demo", "gmaps_lat": None, "gmaps_lng": None}
        with mock.patch.object(admin.db, "get_development", return_value=dev), \
             mock.patch.object(admin.db, "set_development_gmaps") as save:
            response = self.client.post(
                "/dev/demo/location",
                data={"latitude": "20.21", "longitude": "-87.46", "address": "Tulum"},
                follow_redirects=False,
            )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/dev/demo?saved=1")
        save.assert_called_once_with("demo", 20.21, -87.46, "Tulum")

    def test_google_map_url_coordinates_are_extracted(self):
        urls = [
            "https://www.google.com/maps/@20.2119,-87.4631,17z",
            "https://www.google.com/maps/search/?api=1&query=20.2119%2C-87.4631",
            "https://www.google.com/maps/data=!3d20.2119!4d-87.4631",
            "https://maps.apple.com/?ll=20.2119,-87.4631",
            "https://www.openstreetmap.org/#map=17/20.2119/-87.4631",
        ]
        for url in urls:
            self.assertEqual(
                admin.extract_coords_from_map_url(url),
                (20.2119, -87.4631),
            )

    def test_map_url_endpoint_rejects_urls_without_coordinates(self):
        response = self.client.get(
            "/api/parse-map-url",
            params={"url": "https://www.google.com/maps/search/Tulum"},
        )
        self.assertEqual(response.status_code, 400)

    def test_short_google_url_is_expanded_before_parsing(self):
        response = mock.Mock(url="https://www.google.com/maps/@20.2119,-87.4631,17z")
        with mock.patch.object(admin.requests, "head", return_value=response):
            result = self.client.get(
                "/api/parse-map-url",
                params={"url": "https://maps.app.goo.gl/example"},
            )
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json(), {"latitude": 20.2119, "longitude": -87.4631})

    def test_google_search_returns_place_candidates(self):
        places = {
            "status": "OK",
            "results": [{
                "name": "Demo Residence",
                "formatted_address": "Tulum, Q.R., Mexico",
                "place_id": "place_1",
                "geometry": {"location": {"lat": 20.2119, "lng": -87.4631}},
            }],
        }
        with mock.patch.object(admin, "_google_api_key", return_value="test-key"), \
             mock.patch.object(admin, "_google_json", return_value=places):
            result = self.client.get("/api/google-search", params={"q": "Demo Residence"})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()["results"][0]["name"], "Demo Residence")
        self.assertEqual(result.json()["results"][0]["latitude"], 20.2119)


if __name__ == "__main__":
    unittest.main()
