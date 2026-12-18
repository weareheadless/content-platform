# -*- coding: utf-8 -*-
"""Item 4: one function owns approved copy, and every write path goes through it.

The facts a listing publishes are approved by the listing review; the words a
buyer reads are approved by `copy_review`. `operations_service.ensure_approved_copy`
is the single place that asks that question, and these tests pin what it must
guarantee:

- a publication freezes the approved bundle on the revision, the revision reads
  it back with a hash, and the sync submits exactly those blocks;
- a rejection writes no revision, no obligation and no frozen copy, and the job
  error names the blocking findings;
- a delivery whose revision has no frozen copy freezes it once, and a retry
  spends no model call;
- an operator or catalogue sync pins no revision but still gates the latest one;
- a stored freeze is not overwritten by a different bundle without `refresh`;
- a held consumer is refused before the gate is even consulted.

The copy gate is the real `copy_review.review_copy` throughout; only the model
callable (`complete`) and the copy/translation writers are injected, and the Wix
transport is mocked.
"""
from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import (config, copy_review, db, job_service, operations_service,
                        wix_content, wix_service, wix_translation)
from publication_flow_stub import flow_result

_WORKER_PATH = Path(__file__).resolve().parent.parent / "scripts" / "run_catalog_jobs.py"
_spec = importlib.util.spec_from_file_location("run_catalog_jobs_copy_gate", _WORKER_PATH)
run_catalog_jobs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run_catalog_jobs)

SLUG = "copy-gate"

# The same unit the copy gate's own tests use: 68 m², two bedrooms, 3,150,000 MXN.
PAYLOAD = {
    "development": {"name": "Demo Residences", "location": "Tulum",
                    "zone": "Region 15", "property_type": "Condo",
                    "status": "Presale", "price_range": "MXN 3,150,000"},
    "structured": {
        "subject_kind": "unit",
        "bedrooms": 2, "bedrooms_min": 2, "bedrooms_max": 2, "bathrooms": 2,
        "size_m2_min": 68.0, "size_m2_max": 68.0,
        "price_range": "MXN 3,150,000", "currency": "MXN",
        "unit_types": "2 Bedroom", "amenities": ["pool", "gym"],
        "description": "Two bedroom residences from 3,150,000 MXN.",
    },
    "typed_facts": {},
}

EVIDENCE_TEXT = ("Two bedroom residences from 3,150,000 MXN. 68 m2 built area. "
                 "Delivery December 2027. Rooftop pool and gym.")

EN_DESCRIPTION = (
    "<h2>A two-bedroom home in Region 15</h2><p>This 68 m² two-bedroom, two-bathroom "
    "condo in Region 15, Tulum is part of Demo Residences and is delivered in December "
    "2027 with a rooftop pool and gym.</p>"
)
ES_DESCRIPTION = (
    "<h2>Un departamento de dos recámaras en Región 15</h2><p>Este condominio de 68 m² "
    "con dos recámaras y dos baños en Región 15, Tulum forma parte de Demo Residences y "
    "se entrega en diciembre de 2027 con alberca en azotea y gimnasio.</p>"
)

EN_BUNDLE = {
    "seo_title": "Demo Residences | two-bedroom condos in Tulum",
    "meta_description": "Two-bedroom condos from 3,150,000 MXN in Region 15, Tulum.",
    "intro_html": "<p>Demo Residences offers two-bedroom homes in Region 15, Tulum.</p>",
    "description_html": EN_DESCRIPTION,
    "amenities_html": "<ul><li>Rooftop pool</li><li>Gym</li></ul>",
    "source_hash": "abc123",
    "writer_version": "legacy-wix-writer-v40",
}
ES_BUNDLE = {
    "seo_title": "Demo Residences | departamentos en Tulum",
    "meta_description": "Departamentos desde 3,150,000 MXN en Región 15, Tulum.",
    "intro_html": "<p>Demo Residences ofrece departamentos en Región 15, Tulum.</p>",
    "description_html": ES_DESCRIPTION,
    "amenities_html": "<ul><li>Alberca en azotea</li><li>Gimnasio</li></ul>",
    "writer_version": "wix-es-writer-v1",
}

# A bundle as an older revision carries it, with content that cannot be confused
# with anything a generator in this test would produce.
FROZEN = {
    "seo_title": "Frozen title",
    "meta_description": "Frozen meta description for this listing.",
    "intro_html": "<p>Frozen introduction.</p>",
    "description_html": "<p>Frozen description of the property that was approved.</p>",
    "amenities_html": "<ul><li>Frozen amenity</li></ul>",
    "source_hash": "frozen-source",
    "writer_version": "legacy-wix-writer-v40",
    "es": {"description_html": "<p>Descripción congelada de la propiedad.</p>",
           "meta_description": "Descripción congelada de la propiedad.",
           "intro_html": "<p>Introducción congelada.</p>",
           "writer_version": "wix-es-writer-v1"},
}

OTHER = {
    "seo_title": "Regenerated title for Demo Residences",
    "meta_description": "Regenerated meta description for Demo Residences in Tulum.",
    "intro_html": "<p>Regenerated introduction for Demo Residences in Region 15.</p>",
    "description_html": (
        "<h2>Regenerated overview</h2><p>This 68 m² two-bedroom condo in Region 15, "
        "Tulum is part of Demo Residences and is delivered in December 2027 with a "
        "rooftop pool and gym.</p>"
    ),
    "amenities_html": "<ul><li>Regenerated amenity</li></ul>",
    "source_hash": "regenerated-source",
    "writer_version": "legacy-wix-writer-v40",
    "es": {
        "seo_title": "Título regenerado para Demo Residences",
        "meta_description": "Descripción regenerada para Demo Residences en Tulum.",
        "intro_html": "<p>Introducción regenerada para Demo Residences en Región 15.</p>",
        "description_html": (
            "<h2>Descripción regenerada</h2><p>Este condominio de 68 m² con dos "
            "recámaras y dos baños en Región 15, Tulum forma parte de Demo Residences "
            "y se entrega en diciembre de 2027 con alberca en azotea y gimnasio.</p>"
        ),
        "amenities_html": "<ul><li>Amenidad regenerada</li></ul>",
        "writer_version": "wix-es-writer-v1",
    },
}

FINDING = {
    "block": "description_html",
    "problem": "the overview describes the architect's company, not this property",
    "instruction": "replace it with a description of this unit and its supported facts",
    "evidence_ref": "brochure.pdf: Two bedroom residences from 3,150,000 MXN",
}


class Stub:
    """A model callable: findings for the editor, text for the writer."""

    def __init__(self, editor=None, writer=None):
        self.calls: list[str] = []
        self._editor = editor or (lambda prompt: {"findings": []})
        self._writer = writer or (lambda prompt: "")

    def __call__(self, prompt):
        self.calls.append(prompt)
        if "EDITOR FINDINGS" in prompt:
            return self._writer(prompt)
        return self._editor(prompt)

    @property
    def editor_calls(self):
        return [prompt for prompt in self.calls if "EDITOR FINDINGS" not in prompt]


class _GateTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        patch = mock.patch.object(config, "CATALOG_DB", Path(self.dir.name) / "t.db")
        patch.start()
        self.addCleanup(patch.stop)
        db._local.conn = None
        self.addCleanup(setattr, db._local, "conn", None)
        db.init_db()
        self.storage = Path(self.dir.name) / "storage"
        self.storage.mkdir(exist_ok=True)
        db.insert_development(
            {"slug": SLUG, "name": "Demo Residences", "location": "Tulum",
             "zone": "Region 15", "property_type": "Condo", "status": "Presale"},
            lifecycle_state="active", canonical_source="test",
        )
        db.update_development_fields(SLUG, {"data_state": "current"})
        # The review reads its evidence through `listing_review._read_sources`,
        # so the source text has to be a real stored document.
        text_path = self.storage / "brochure.txt"
        text_path.write_text(EVIDENCE_TEXT, encoding="utf-8")
        brochure = self.storage / "brochure.pdf"
        brochure.write_bytes(b"brochure")
        db.upsert_document({
            "dev_slug": SLUG, "drive_file_id": "brochure",
            "drive_name": "brochure.pdf", "doc_type": "price_list",
            "mime_type": "application/pdf", "local_path": str(brochure),
            "text_path": str(text_path), "text_chars": len(EVIDENCE_TEXT),
            "md5": "brochure-md5",
        })

    # ── fixtures ───────────────────────────────────────────────────────────

    @contextlib.contextmanager
    def gate(self, *, editor=None, writer=None, english=None, spanish=None):
        """The real copy gate, an injected model callable, no writer transport.

        `wix_content`/`wix_translation` generation is replaced so nothing here
        calls a provider or writes a copy cache; the review itself is the real
        `copy_review.review_copy` with `complete=stub`.
        """
        stub = Stub(editor=editor, writer=writer)
        real = copy_review.review_copy

        def call(dev, payload, *, evidence=None, generated, complete=None,
                 previous=None, settled=None):
            return real(dev, payload, evidence=evidence, generated=generated,
                        complete=stub, previous=previous, settled=settled)

        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(
                wix_content, "get_or_generate",
                side_effect=lambda dev, payload: dict(english or EN_BUNDLE)))
            stack.enter_context(mock.patch.object(
                wix_translation, "get_or_generate",
                side_effect=lambda dev, payload, generated=None: dict(
                    spanish or ES_BUNDLE)))
            stack.enter_context(mock.patch.object(
                copy_review, "review_copy", side_effect=call))
            yield stub

    def _draft(self, payload=None, *, content_hash="draft-hash"):
        payload = payload or PAYLOAD
        return db.save_publication_draft(
            SLUG, "mcp", generated_payload=payload, overrides={},
            effective_payload=payload, validation_result={"valid": True},
            content_hash=content_hash,
        )

    def _job(self, draft):
        return {
            "id": 4242, "dev_slug": SLUG, "requested_by": "test",
            "progress_json": json.dumps({
                "draft_id": draft["id"], "revision": draft["revision"],
                "content_hash": draft["content_hash"],
                "mcp_draft_id": draft["id"], "mcp_revision": draft["revision"],
                "mcp_content_hash": draft["content_hash"],
                # The fact review is already covered elsewhere; this file is
                # about the copy gate, which runs after it.
                "allow_incomplete_review": True,
                "override_reason": "copy gate fixture",
            }),
        }

    def _revision(self, payload=None, *, content_hash="hash-1", generated=None):
        payload = payload or PAYLOAD
        created = db.create_publication_with_deliveries(
            SLUG, "mcp", payload=payload, content_hash=content_hash,
            delivery_targets=["atlas", "wix"],
            generated_content=generated,
        )
        return created["revision"]

    def _delivery_job(self, revision_id, *, item_id="item-1"):
        with mock.patch.object(wix_service, "sync_blockers", return_value=[]):
            job = job_service.enqueue(
                "sync_wix_listing", SLUG, requested_by="test",
                progress={
                    "confirmation": wix_service.confirmation_token(SLUG),
                    "mcp_publication_revision_id": revision_id,
                    "wix_item_id": item_id,
                    "trigger": "delivery_obligation",
                },
                idempotency_key=f"delivery:{revision_id}:wix",
            )
        return db.get_job(job["id"])

    def _operator_job(self):
        with mock.patch.object(wix_service, "sync_blockers", return_value=[]):
            job = job_service.enqueue(
                "sync_wix_listing", SLUG, requested_by="operator",
                progress={"confirmation": wix_service.confirmation_token(SLUG)},
                idempotency_key=f"operator:{SLUG}",
            )
        return db.get_job(job["id"])

    def _revision_count(self):
        return db.get_conn().execute(
            "SELECT COUNT(*) FROM publication_revisions WHERE dev_slug=?",
            (SLUG,)).fetchone()[0]

    def _cache_rows(self):
        return db.get_conn().execute(
            "SELECT COUNT(*) FROM wix_content_cache WHERE dev_slug=?",
            (SLUG,)).fetchone()[0]

    def _sync_ok(self):
        return mock.patch.object(
            run_catalog_jobs.wix_service, "sync_development",
            return_value={"status": "succeeded", "action": "updated",
                          "item_id": "item-1", "published": True})


class PublicationFreezeTest(_GateTest):
    def test_the_publication_freezes_the_flow_bundle_on_its_revision(self):
        draft = self._draft()
        result_flow = flow_result(
            bundle={**EN_BUNDLE, "es": ES_BUNDLE},
            verified_facts=None,
            confidence={"level": "medium", "reasons": ["sources may be outdated"],
                        "sources_newest": "2024-01-01"},
            audit=[{"round": "check", "field": "bathrooms",
                    "problem": "check the bathroom count", "kind": "fact_suspicion"}],
            removed_sentences=["An unsupported sentence."],
            sources_newest="2024-01-01",
        )
        with mock.patch.object(operations_service.read_write_check, "run",
                               return_value=result_flow) as flow, \
             mock.patch.object(copy_review, "review_copy") as review, \
             mock.patch.object(operations_service, "ensure_approved_copy") as ensure:
            result = operations_service.complete_mcp_publication(self._job(draft))

        flow.assert_called_once_with(SLUG)
        review.assert_not_called()
        ensure.assert_not_called()
        revision = result["publication_revision"]
        frozen = revision["generated_content"]
        self.assertEqual(frozen["seo_title"], EN_BUNDLE["seo_title"])
        self.assertEqual(frozen["description_html"], EN_DESCRIPTION)
        self.assertEqual(frozen["es"]["description_html"], ES_DESCRIPTION)
        self.assertEqual(frozen["flow"], "read_write_check")
        self.assertEqual(frozen["confidence"]["level"], "medium")
        self.assertIn("sources may be outdated", frozen["confidence"]["reasons"])
        self.assertEqual(frozen["audit"][0]["field"], "bathrooms")
        self.assertEqual(frozen["removed_sentences"], ["An unsupported sentence."])
        self.assertIn("verified_facts", frozen)
        canonical = hashlib.sha256(json.dumps(
            frozen, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        self.assertEqual(revision["generated_content_hash"], canonical)
        self.assertEqual(revision["confidence"]["level"], "medium")
        self.assertEqual(result["confidence"]["level"], "medium")

        # Every read helper returns the same frozen content and hash.
        by_id = db.get_publication_revision_by_id(revision["id"])
        latest = db.get_latest_publication_revision(SLUG, "mcp")
        for read in (by_id, latest):
            self.assertEqual(read["generated_content"], frozen)
            self.assertEqual(read["generated_content_hash"], canonical)
            self.assertEqual(read["confidence"]["level"], "medium")

    def test_a_failed_flow_writes_no_revision_obligation_or_cached_copy(self):
        draft = self._draft()
        failure = flow_result(
            status="failed", bundle=None, errors=[
                "READ returned invalid JSON after one re-ask: bad output"],
            failure_kind="failed",
        )
        with mock.patch.object(operations_service.read_write_check, "run",
                               return_value=failure):
            with self.assertRaises(RuntimeError) as raised:
                operations_service.complete_mcp_publication(self._job(draft))

        self.assertIn("READ returned invalid JSON", str(raised.exception))
        self.assertEqual(self._revision_count(), 0)
        self.assertEqual(db.list_publication_deliveries(SLUG), [])
        self.assertEqual(self._cache_rows(), 0)
        self.assertNotEqual(
            db.get_publication_draft(SLUG, "mcp", draft_id=draft["id"])["status"],
            "published")
        self.assertEqual(
            [job for job in db.list_jobs(dev_slug=SLUG)
             if job["job_type"] == "sync_wix_listing"], [])

    def test_the_failed_job_names_the_flow_failure(self):
        draft = self._draft()
        job = job_service.enqueue(
            "publish_mcp", SLUG, requested_by="test", progress=json.loads(
                self._job(draft)["progress_json"]),
        )
        failure = flow_result(
            status="failed", bundle=None,
            errors=["writer returned incomplete EN/ES bundle"],
            failure_kind="failed",
        )
        with mock.patch.object(operations_service.read_write_check, "run",
                               return_value=failure):
            outcome = run_catalog_jobs.run_once()

        self.assertEqual(outcome["status"], "failed")
        self.assertIn("writer returned incomplete EN/ES bundle", outcome["error"])
        self.assertEqual(db.get_job(job["id"])["status"], "failed")
        self.assertEqual(self._revision_count(), 0)

class DeliverySubmitTest(_GateTest):
    def test_the_sync_submits_exactly_the_frozen_blocks(self):
        payload = dict(PAYLOAD)
        revision = self._revision(payload, generated=FROZEN)
        job = self._delivery_job(revision["id"])
        with mock.patch.object(wix_content, "get_or_generate") as generate, \
                mock.patch.object(copy_review, "review_copy") as review, \
                mock.patch.object(operations_service, "ensure_approved_copy") as ensure, \
                self._sync_ok() as sync:
            run_catalog_jobs._run_wix_sync(job)

        generate.assert_not_called()
        review.assert_not_called()
        ensure.assert_not_called()
        _, kwargs = sync.call_args
        self.assertEqual(kwargs["generated_content_override"], FROZEN)

        # And the map the write is built from carries those exact words.
        with mock.patch.object(config, "WIX_HEADLESS_ENABLED", True):
            fields = wix_service.listing_field_map()(
                db.get_development(SLUG), payload,
                generated_content=kwargs["generated_content_override"])
            spanish = wix_translation.translation_fields(
                fields, kwargs["generated_content_override"]["es"])
        self.assertEqual(fields["metaDescription"], FROZEN["meta_description"])
        self.assertIn(FROZEN["description_html"], fields["description"])
        # The Headless `Listings` target keys Spanish copy by its own fields, so the
        # frozen description lands in `description` (RICH_TEXT), not the retired
        # Editor `introduction2`.
        self.assertIn(FROZEN["es"]["description_html"], spanish["description"])
        self.assertEqual(spanish["metaDescription"],
                         FROZEN["es"]["meta_description"])

    def test_a_delivery_reuses_the_frozen_bundle_on_a_retry_without_a_model_call(self):
        revision = self._revision(generated=FROZEN)
        job = self._delivery_job(revision["id"])
        with mock.patch.object(copy_review, "review_copy") as review, \
                mock.patch.object(wix_content, "get_or_generate") as generate, \
                mock.patch.object(operations_service, "ensure_approved_copy") as ensure, \
                self._sync_ok() as sync:
            run_catalog_jobs._run_wix_sync(job)
            first = sync.call_args.kwargs["generated_content_override"]
            self.assertEqual(first, FROZEN)
            frozen = db.get_publication_revision_by_id(revision["id"])
            self.assertEqual(frozen["generated_content"], FROZEN)
            self.assertIsNotNone(frozen["generated_content_hash"])

            # A retry of the same delivery reuses the freeze: no model call.
            run_catalog_jobs._run_wix_sync(db.get_job(job["id"]))
            self.assertEqual(sync.call_args.kwargs["generated_content_override"], first)
        review.assert_not_called()
        generate.assert_not_called()
        ensure.assert_not_called()

    def test_a_delivery_never_reviews_a_newer_revisions_copy(self):
        older = self._revision(content_hash="hash-old", generated=FROZEN)
        newer = self._revision(content_hash="hash-new", generated=OTHER)
        self.assertGreater(newer["id"], older["id"])
        with self.gate() as stub:
            approved = operations_service.ensure_approved_copy(
                SLUG, revision=db.get_publication_revision_by_id(older["id"]))
        self.assertEqual(approved, FROZEN)
        self.assertEqual(stub.calls, [])


class RejectionOnDeliveryTest(_GateTest):
    def test_a_delivery_without_frozen_content_fails_visibly(self):
        revision = self._revision(generated=None)
        job = self._delivery_job(revision["id"])
        with mock.patch.object(copy_review, "review_copy") as review, \
                mock.patch.object(wix_content, "get_or_generate") as generate, \
                self._sync_ok() as sync:
            with self.assertRaises(run_catalog_jobs.JobExecutionError) as raised:
                run_catalog_jobs._run_wix_sync(job)
        sync.assert_not_called()
        review.assert_not_called()
        generate.assert_not_called()
        self.assertIn("no frozen content bundle", str(raised.exception))
        obligation = db.get_publication_delivery(SLUG, revision["id"], "wix")
        self.assertEqual(obligation["state"], "failed")
        self.assertIn("no frozen content bundle", obligation["last_error"])
        self.assertIsNone(obligation["verified_at"])
        self.assertIsNone(
            db.get_publication_revision_by_id(revision["id"])["generated_content"])


class OperatorSyncTest(_GateTest):
    def test_a_pinned_delivery_passes_the_revisions_recorded_omissions(self):
        created = db.create_publication_with_deliveries(
            SLUG, "mcp", payload=PAYLOAD, content_hash="hash-1",
            delivery_targets=["atlas", "wix"], generated_content=FROZEN,
            review_omitted_fields=["bedrooms_min", "bedrooms_max"],
        )
        job = self._delivery_job(created["revision"]["id"])
        with self._sync_ok() as sync:
            run_catalog_jobs._run_wix_sync(job)
        self.assertEqual(sync.call_args.kwargs["omitted"],
                         ["bedrooms_min", "bedrooms_max"])
        self.assertEqual(sync.call_args.kwargs["payload_override"], PAYLOAD)

    def test_an_operator_sync_uses_the_latest_revisions_freeze(self):
        self._revision(generated=FROZEN)
        job = self._operator_job()
        with mock.patch.object(wix_content, "get_or_generate") as generate, \
                self._sync_ok() as sync:
            progress = run_catalog_jobs._run_wix_sync(job)
        generate.assert_not_called()
        _, kwargs = sync.call_args
        self.assertEqual(kwargs["generated_content_override"], FROZEN)
        self.assertEqual(progress["stage"], "wix_sync_complete")

    def test_an_operator_sync_refuses_a_revision_without_frozen_content(self):
        self._revision(generated=None)
        job = self._operator_job()
        with mock.patch.object(copy_review, "review_copy") as review, \
                self._sync_ok() as sync:
            with self.assertRaises(run_catalog_jobs.JobExecutionError) as raised:
                run_catalog_jobs._run_wix_sync(job)
        sync.assert_not_called()
        review.assert_not_called()
        self.assertIn("no frozen content bundle", str(raised.exception))


class StaleFreezeTest(_GateTest):
    def test_a_stored_freeze_is_not_overwritten_without_refresh(self):
        revision = self._revision(generated=FROZEN)
        with self.gate(english=OTHER) as stub:
            approved = operations_service.ensure_approved_copy(
                SLUG, revision=db.get_publication_revision_by_id(revision["id"]))
        self.assertEqual(approved, FROZEN)
        self.assertEqual(stub.calls, [])
        self.assertEqual(
            db.get_publication_revision_by_id(revision["id"])["generated_content"],
            FROZEN)

    def test_refresh_reviews_again_and_replaces_the_freeze(self):
        revision = self._revision(generated=FROZEN)
        spanish = dict(OTHER["es"])
        with self.gate(english=OTHER, spanish=spanish):
            approved = operations_service.ensure_approved_copy(
                SLUG, revision=db.get_publication_revision_by_id(revision["id"]),
                refresh=True)
        self.assertEqual(approved, {**OTHER, "es": spanish})
        stored = db.get_publication_revision_by_id(revision["id"])
        self.assertEqual(stored["generated_content"], {**OTHER, "es": spanish})
        self.assertIsNotNone(stored["generated_content_hash"])

    def test_a_rejected_refresh_keeps_the_previous_freeze(self):
        revision = self._revision(generated=FROZEN)
        with self.gate(english=OTHER, editor=lambda prompt: {"findings": [FINDING]},
                       writer=lambda prompt: ""):
            with self.assertRaises(operations_service.PublicationCopyBlocked):
                operations_service.ensure_approved_copy(
                    SLUG, revision=db.get_publication_revision_by_id(revision["id"]),
                    refresh=True)
        self.assertEqual(
            db.get_publication_revision_by_id(revision["id"])["generated_content"],
            FROZEN)


class HoldTest(_GateTest):
    def test_a_held_consumer_is_refused_before_the_gate_is_consulted(self):
        revision = self._revision(generated=None)
        job = self._delivery_job(revision["id"])
        db.set_delivery_hold("wix", reason="release review", actor="owner")
        with mock.patch.object(operations_service, "ensure_approved_copy") as gate, \
                self._sync_ok() as sync:
            progress = run_catalog_jobs._run_wix_sync(job)
        gate.assert_not_called()
        sync.assert_not_called()
        self.assertEqual(progress["stage"], "delivery_held")
        obligation = db.get_publication_delivery(SLUG, revision["id"], "wix")
        self.assertEqual(obligation["state"], "held")
        self.assertEqual(obligation["attempts"], 0)
        self.assertIsNone(
            db.get_publication_revision_by_id(revision["id"])["generated_content"])


if __name__ == "__main__":
    unittest.main()
