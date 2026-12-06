# -*- coding: utf-8 -*-
"""Route and asset smoke tests for the operations dashboard."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from web import admin  # noqa: E402


class OperationsWebTest(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(admin.app)

    def test_operations_page_is_canonical_and_exposes_quick_actions(self):
        with mock.patch.object(admin, "_ops_init"):
            response = self.client.get("/operations")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Clear the easy work first.", response.text)
        self.assertIn("Pipeline inventory", response.text)
        self.assertIn(">Action</th>", response.text)
        self.assertIn(">Quick actions</h2>", response.text)
        self.assertIn("Actions today", response.text)
        self.assertIn('id="ops-quick-dialog"', response.text)
        self.assertIn("/operations.js", response.text)
        self.assertIn('id="manual-drive-intake"', response.text)
        self.assertIn('name="drive_url"', response.text)

    def test_legacy_dashboard_redirects_to_operations(self):
        response = self.client.get(
            "/dashboard", params={"q": "Demo", "view": "ready"},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["location"], "/operations?q=Demo&mcp_state=ready")

    def test_root_redirects_to_operations(self):
        response = self.client.get("/", follow_redirects=False)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["location"], "/operations?missing_field=location")

    def test_operations_detail_page_renders_for_existing_development(self):
        with mock.patch.object(admin, "_ops_init"), \
             mock.patch.object(admin.db, "get_development", return_value={"slug": "alpha"}):
            response = self.client.get("/operations/alpha")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Development / review surface", response.text)
        self.assertIn("Publish this listing", response.text)
        self.assertIn("Full republish", response.text)
        self.assertIn("MCP draft", response.text)
        self.assertIn("Document categories", response.text)
        self.assertIn("Force extraction", response.text)
        self.assertIn("does not enqueue a job", response.text)
        self.assertIn("Susi (Wix) sync", response.text)
        self.assertIn('id="detail-wix-state"', response.text)
        self.assertIn('id="detail-casamigo-state"', response.text)
        self.assertNotIn('id="detail-webflow-state"', response.text)
        self.assertNotIn("Webflow draft", response.text)
        self.assertIn('id="wix-preview"', response.text)
        self.assertIn("/operations-detail.js", response.text)

    def test_manual_candidate_form_creates_candidate_and_redirects_to_review(self):
        created = {"development": {"slug": "manual-villas"}, "created": True}
        with mock.patch.object(admin, "_init"), \
             mock.patch.object(admin.development_service, "create_candidate", return_value=created) as create:
            response = self.client.post(
                "/candidate",
                data={
                    "name": "Manual Villas",
                    "drive_url": "https://drive.google.com/drive/folders/Abcdefghijk_1234567890",
                },
                follow_redirects=False,
            )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(
            response.headers["location"],
            "/dev/manual-villas?notice=Drive%20source%20candidate%20created&return_to=%2Foperations",
        )
        create.assert_called_once_with(
            "Manual Villas", "https://drive.google.com/drive/folders/Abcdefghijk_1234567890",
            slug=None, actor="local-admin",
        )

    def test_operations_detail_preserves_filtered_inventory_return_path(self):
        with mock.patch.object(admin, "_ops_init"), \
             mock.patch.object(admin.db, "get_development", return_value={"slug": "alpha"}):
            response = self.client.get(
                "/operations/alpha",
                params={"return_to": "/operations?wix_state=live&page=2"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertIn(
            'href="/operations?wix_state=live&amp;page=2"', response.text,
        )
        self.assertIn(
            'data-return-to="/operations?wix_state=live&amp;page=2"', response.text,
        )

    def test_operations_summary_reports_both_consumer_states(self):
        summary = {
            "counts": {"active_jobs": 2},
            "wix_states": {"live": 3, "draft": 1, "retired": 1, "absent": 5},
            "casamigo_states": {"live": 2, "absent": 8},
        }
        with mock.patch.object(admin, "_ops_init"), \
             mock.patch.object(admin.operations_service, "summary", return_value=summary):
            response = self.client.get("/api/ops/summary")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["wix_states"]["live"], 3)
        self.assertEqual(payload["casamigo_states"]["live"], 2)
        self.assertNotIn("webflow_states", payload)
        self.assertNotIn("needs_webflow", payload["counts"])

    def test_operations_development_state_reports_consumer_states(self):
        state = {
            "dev_slug": "alpha", "city": "Tulum", "mcp_state": "ready",
            "wix_state": "retired", "casamigo_state": "absent",
        }
        with mock.patch.object(admin, "_ops_init"), \
             mock.patch.object(
                 admin.operations_service, "get_state", return_value=state,
             ):
            response = self.client.get("/api/ops/developments/alpha/state")
        self.assertEqual(response.status_code, 200)
        payload = response.json()["state"]
        self.assertEqual(payload["wix_state"], "retired")
        self.assertEqual(payload["casamigo_state"], "absent")
        self.assertNotIn("webflow_state", payload)

    def test_operations_developments_api_accepts_consumer_state_filters(self):
        result = {"total": 0, "page": 1, "page_size": 50, "rows": []}
        with mock.patch.object(admin, "_ops_init"), \
             mock.patch.object(
                 admin.operations_service, "list_development_states",
                 return_value=result,
             ) as listing:
            response = self.client.get(
                "/api/ops/developments",
                params={"wix_state": "live", "casamigo_state": "absent"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["rows"], [])
        self.assertEqual(listing.call_args.kwargs["wix_state"], "live")
        self.assertEqual(listing.call_args.kwargs["casamigo_state"], "absent")

    def test_operations_summary_uses_versioned_envelope(self):
        with mock.patch.object(admin, "_ops_init"), \
             mock.patch.object(
                 admin.operations_service, "summary",
                 return_value={"counts": {"active_jobs": 2}},
             ):
            response = self.client.get("/api/ops/summary")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["schema_version"], "ops.v1")
        self.assertEqual(payload["counts"]["active_jobs"], 2)

    def test_scanner_daily_summary_endpoint_returns_projection(self):
        report = {
            "schema_version": "scanner.daily.v1",
            "period": {"date": "2026-09-21"},
            "status": "attention",
            "actions": [],
        }
        with mock.patch.object(admin, "_ops_init"), \
             mock.patch.object(admin.scanner_report, "daily_summary", return_value=report) as summary:
            response = self.client.get("/api/ops/scanner/daily", params={"date": "2026-09-21"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["schema_version"], "scanner.daily.v1")
        summary.assert_called_once_with(report_date="2026-09-21")

    def test_webflow_match_endpoint_exposes_review_state(self):
        with mock.patch.object(admin, "_ops_init"), \
             mock.patch.object(
                 admin.operations_service, "webflow_match_data",
                 return_value={"status": "ok", "match_state": "ambiguous", "candidates": [{"item_id": "one"}]},
             ):
            response = self.client.get("/api/ops/developments/alpha/webflow-match")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["match_state"], "ambiguous")

    def test_wix_preview_endpoint_is_read_only_and_returns_fields(self):
        preview = {
            "dev_slug": "alpha", "can_sync": False,
            "blockers": ["WIX_COLLECTION_ID is not configured"],
            "fields": {"title": "Alpha"},
        }
        with mock.patch.object(admin, "_ops_init"), \
             mock.patch.object(admin.wix_service, "preview", return_value=preview) as build_preview:
            response = self.client.get("/api/ops/developments/alpha/wix-preview")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["fields"]["title"], "Alpha")
        build_preview.assert_called_once_with("alpha")

    def test_wix_sync_endpoint_requires_confirmation_and_queues_job(self):
        job = {"id": 74, "status": "queued", "job_type": "sync_wix_listing"}
        with mock.patch.object(admin, "_ops_init"), \
             mock.patch.object(admin.job_service, "enqueue", return_value=job) as enqueue:
            response = self.client.post(
                "/api/ops/developments/alpha/wix-sync",
                json={"confirmation": "sync-wix:alpha"},
            )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["job"]["id"], 74)
        enqueue.assert_called_once_with(
            "sync_wix_listing", "alpha", requested_by="local-admin",
            progress={"confirmation": "sync-wix:alpha"},
            idempotency_key="wix-sync:alpha",
        )

    def test_document_review_endpoint_exposes_category_options(self):
        review = {
            "documents": [{"drive_file_id": "payment-plan", "doc_type": "price_list"}],
            "category_options": [{"value": "financing_plan", "label": "Financing plan"}],
            "counts": {"documents": 1, "manual_overrides": 0},
        }
        with mock.patch.object(admin, "_ops_init"), \
             mock.patch.object(admin.operations_service, "document_review", return_value=review):
            response = self.client.get("/api/ops/developments/alpha/documents")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["documents"][0]["doc_type"], "price_list")
        self.assertEqual(response.json()["category_options"][0]["value"], "financing_plan")

    def test_document_category_endpoint_forwards_reviewed_changes(self):
        result = {
            "documents": [], "category_options": [], "counts": {},
            "updated": [{"drive_file_id": "payment-plan", "doc_type": "financing_plan"}],
            "draft": {"id": 22},
        }
        with mock.patch.object(admin, "_ops_init"), \
             mock.patch.object(
                 admin.operations_service, "set_document_categories", return_value=result,
             ) as save:
            response = self.client.patch(
                "/api/ops/developments/alpha/documents",
                json={
                    "changes": [{"drive_file_id": "payment-plan", "doc_type": "financing_plan"}],
                },
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["draft"]["id"], 22)
        save.assert_called_once_with(
            "alpha", [{"drive_file_id": "payment-plan", "doc_type": "financing_plan"}],
            actor="local-admin",
        )

    def test_document_visibility_endpoint_forwards_explicit_boolean(self):
        result = {"document": {"drive_file_id": "tax-file", "publicly_shareable": False}}
        with mock.patch.object(admin, "_ops_init"), \
             mock.patch.object(
                 admin.operations_service, "set_document_public_visibility", return_value=result,
             ) as set_visibility:
            response = self.client.patch(
                "/api/ops/developments/alpha/documents/tax-file/visibility",
                json={"publicly_shareable": False, "actor": "local-admin"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["document"]["publicly_shareable"])
        set_visibility.assert_called_once_with(
            "alpha", "tax-file", publicly_shareable=False, actor="local-admin",
        )

    def test_document_extraction_endpoint_queues_forced_run(self):
        with mock.patch.object(admin, "_ops_init"), \
             mock.patch.object(
                  admin.operations_service, "queue_extraction",
                  return_value={"status": "queued", "job": {"id": 31}},
             ) as queue:
            response = self.client.post(
                "/api/ops/developments/alpha/documents/extract",
                json={},
            )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["job"]["id"], 31)
        queue.assert_called_once_with("alpha", actor="local-admin")

    def test_mcp_generate_endpoint_forwards_current_revision(self):
        with mock.patch.object(admin, "_ops_init"), \
             mock.patch.object(
                  admin.operations_service, "generate_mcp_draft",
                  return_value={"id": 22, "revision": 3},
             ) as generate:
            response = self.client.post(
                "/api/ops/developments/alpha/drafts/mcp/generate",
                json={"revision": 2},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["draft"]["revision"], 3)
        generate.assert_called_once_with(
            "alpha", actor="local-admin", expected_revision=2,
        )

    def test_webflow_match_link_is_an_explicit_review_action(self):
        with mock.patch.object(admin, "_ops_init"), \
             mock.patch.object(
                 admin.operations_service, "link_webflow_candidate",
                 return_value={"status": "remapped", "item_id": "property-one"},
             ) as link:
            response = self.client.post(
                "/api/ops/developments/alpha/webflow-match/link",
                json={"item_id": "property-one", "replace_existing": True},
            )
        self.assertEqual(response.status_code, 200)
        link.assert_called_once_with(
            "alpha", "property-one", replace=True, actor="local-admin",
        )

    def test_retired_webflow_endpoints_are_gone(self):
        for path in (
            "/api/ops/developments/alpha/webflow-stage",
            "/api/ops/developments/alpha/drafts/webflow/publish",
        ):
            response = self.client.post(path, json={})
            self.assertIn(response.status_code, (404, 405), path)

    def test_publish_listing_endpoint_requires_and_forwards_confirmation(self):
        with mock.patch.object(admin, "_ops_init"), \
             mock.patch.object(
                 admin.operations_service, "publish_listing",
                 return_value={"status": "queued", "job": {"id": 19}},
             ) as publish:
            response = self.client.post(
                "/api/ops/developments/alpha/publish-listing",
                json={"confirmation": "publish-listing:alpha"},
            )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["job"]["id"], 19)
        publish.assert_called_once_with(
            "alpha", confirmation="publish-listing:alpha", actor="local-admin",
        )

    def test_full_republish_endpoint_forwards_explicit_mode(self):
        with mock.patch.object(admin, "_ops_init"), \
             mock.patch.object(
                 admin.operations_service, "publish_listing",
                 return_value={"status": "queued", "job": {"id": 20}},
             ) as publish:
            response = self.client.post(
                "/api/ops/developments/alpha/publish-listing",
                json={
                    "confirmation": "full-republish:alpha",
                    "full_republish": True,
                },
            )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["job"]["id"], 20)
        publish.assert_called_once_with(
            "alpha", confirmation="full-republish:alpha", actor="local-admin",
            full_republish=True,
        )

    def test_publish_listing_endpoint_exposes_readiness_blockers(self):
        blocked = admin.operations_service.PublicationBlocked(
            "alpha", [{"code": "location_required", "message": "Location required"}],
        )
        with mock.patch.object(admin, "_ops_init"), \
             mock.patch.object(
                 admin.operations_service, "publish_listing", side_effect=blocked,
             ):
            response = self.client.post(
                "/api/ops/developments/alpha/publish-listing",
                json={"confirmation": "publish-listing:alpha"},
            )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"]["code"], "publication_blocked")
        self.assertEqual(response.json()["detail"]["blockers"][0]["code"], "location_required")

    def test_location_endpoint_reads_confirmed_point(self):
        with mock.patch.object(admin, "_ops_init"), \
             mock.patch.object(
                 admin.operations_service, "get_location",
                 return_value={"latitude": 20.21, "longitude": -87.46},
             ):
            response = self.client.get("/api/ops/developments/alpha/location")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["location"]["latitude"], 20.21)

    def test_location_endpoint_saves_confirmed_point(self):
        with mock.patch.object(admin, "_ops_init"), \
             mock.patch.object(
                 admin.operations_service, "save_location",
                 return_value={"location": {"latitude": 20.21}},
             ) as save:
            response = self.client.patch(
                "/api/ops/developments/alpha/location",
                json={"latitude": 20.21, "longitude": -87.46, "address": "Tulum"},
            )
        self.assertEqual(response.status_code, 200)
        save.assert_called_once_with(
            "alpha", 20.21, -87.46, "Tulum", actor="local-admin",
        )

    def test_browser_assets_are_served_as_javascript(self):
        for path in ("/operations.js", "/operations-detail.js"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertIn("javascript", response.headers["content-type"])

    def test_operations_publish_controls_submit_direct_composite_action(self):
        response = self.client.get("/operations.js")
        self.assertEqual(response.status_code, 200)
        self.assertIn("/publish-listing`,", response.text)
        self.assertIn("confirmation: `publish-listing:${slug}`", response.text)
        self.assertNotIn("Publish ${row.name || slug}?", response.text)
        self.assertIn("URLSearchParams", response.text)
        self.assertIn("history.replaceState", response.text)
        self.assertIn("return_to", response.text)

    def test_detail_document_controls_submit_extraction_action(self):
        response = self.client.get("/operations-detail.js")
        self.assertEqual(response.status_code, 200)
        self.assertIn("/documents/extract", response.text)
        self.assertIn("Force extraction", response.text)

    def test_detail_mcp_refresh_control_shows_synchronous_feedback(self):
        response = self.client.get("/operations-detail.js")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Refreshing...", response.text)
        self.assertIn("No extraction job was created.", response.text)
        self.assertIn("loadTimeline()", response.text)

    def test_detail_publish_control_submits_direct_composite_action(self):
        response = self.client.get("/operations-detail.js")
        self.assertEqual(response.status_code, 200)
        self.assertIn("confirmation: `publish-listing:${slug}`", response.text)
        self.assertNotIn("Publish this reviewed listing to MCP and Webflow?", response.text)

    def test_detail_webflow_controls_are_gone(self):
        response = self.client.get("/operations-detail.js")
        self.assertEqual(response.status_code, 200)
        # W3b replaced the Webflow state and draft surfaces with consumer states.
        self.assertNotIn("canPublishWebflowThroughListingWorkflow", response.text)
        self.assertNotIn("/drafts/webflow", response.text)
        self.assertNotIn("/webflow-match", response.text)
        self.assertNotIn("/webflow-stage", response.text)
        self.assertNotIn("Create staged listing", response.text)
        self.assertIn('$("#detail-wix-state")', response.text)
        self.assertIn('$("#detail-casamigo-state")', response.text)
        self.assertIn("updatePublishButtons();", response.text)

    def test_detail_publication_panel_renders_backend_blocker_details(self):
        response = self.client.get("/operations-detail.js")
        self.assertEqual(response.status_code, 200)
        self.assertIn("publication-action-issues", response.text)
        self.assertIn("renderPublicationIssues", response.text)
        self.assertIn("action.issues", response.text)

    def test_detail_full_republish_control_requires_explicit_mode(self):
        response = self.client.get("/operations-detail.js")
        self.assertEqual(response.status_code, 200)
        self.assertIn("confirmation: `full-republish:${slug}`", response.text)
        self.assertIn("full_republish: true", response.text)

    def test_detail_document_controls_submit_manual_category_changes(self):
        response = self.client.get("/operations-detail.js")
        self.assertEqual(response.status_code, 200)
        self.assertIn("/documents`,", response.text)
        self.assertIn('method: "PATCH"', response.text)
        self.assertIn("renderDocumentError", response.text)
        self.assertIn("Retry loading documents", response.text)
        with mock.patch.object(admin, "_ops_init"), \
             mock.patch.object(admin.db, "get_development", return_value={"slug": "alpha"}):
            detail = self.client.get("/operations/alpha")
        self.assertIn("Save category changes", detail.text)


if __name__ == "__main__":
    unittest.main()
