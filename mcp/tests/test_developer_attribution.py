# -*- coding: utf-8 -*-
"""A developer proven from a CV has to reach the listing, not stop at a table row.

The attribution was computed on every `developer_entity.rebuild()` and then
discarded: `attributed = {slug: key}` was built, used for logging, and thrown away.
So `developers` held 155 entities while 102 developments whose CV named a company
still published no developer at all, and the Wix collection had no field to receive
one.

These pin the whole path: attribution is persisted, the payload resolves it, and
both adapters emit it.
"""
from __future__ import annotations

import unittest
from unittest import mock

from mcp_server import catalog, db, payload_listing, wix_service


class AttributionTest(unittest.TestCase):
    SLUG = "developer-link-test"
    DEV_SLUG = "developer-link-fixture"

    def setUp(self):
        if not db.get_development(self.SLUG):
            db.insert_development({"slug": self.SLUG, "name": "Link Test Dev"},
                                  lifecycle_state="active", canonical_source="test")
        db.upsert_developer_entity(key="fixture builder", slug=self.DEV_SLUG,
                                   name="Fixture Builder")

    def tearDown(self):
        with db.transaction() as conn:
            conn.execute("DELETE FROM documents WHERE dev_slug=?", (self.SLUG,))
            conn.execute("DELETE FROM development_developer WHERE dev_slug=?", (self.SLUG,))
            conn.execute("DELETE FROM developers WHERE slug=?", (self.DEV_SLUG,))
            conn.execute("DELETE FROM developments WHERE slug=?", (self.SLUG,))

    def test_a_link_is_persisted_and_read_back(self):
        db.set_development_developer(self.SLUG, developer_slug=self.DEV_SLUG,
                                     evidence_kind="developer_cv",
                                     evidence={"document": "CV.pdf"})
        link = db.get_development_developer(self.SLUG)
        self.assertEqual(link["developer_slug"], self.DEV_SLUG)
        self.assertEqual(link["evidence_kind"], "developer_cv")

    def current_cv(self):
        db.upsert_document(dict(dev_slug=self.SLUG, drive_file_id="fixture-cv",
                                drive_name="CV.pdf", doc_type="developer_profile",
                                md5="fixture-hash", local_path=""))
        db.set_development_developer(self.SLUG, developer_slug=self.DEV_SLUG,
                                     evidence_kind="developer_cv",
                                     evidence=dict(drive_file_id="fixture-cv", doc_type="developer_profile",
                                                   content_key="md5:fixture-hash"))

    def test_the_payload_resolves_the_developer_from_the_link(self):
        self.current_cv()
        payload = catalog.build_payload(db.get_development(self.SLUG),
                                        include_published=False)
        self.assertEqual((payload.get("development") or {}).get("developer"),
                         "Fixture Builder")
        db.set_document_public_visibility(self.SLUG, "fixture-cv", False)
        payload = catalog.build_payload(db.get_development(self.SLUG), include_published=False)
        self.assertIsNone(payload["development"]["developer"])
        self.assertIsNotNone(db.get_development_developer(self.SLUG))

    def test_legacy_link_remains_auditable_without_claiming_current_evidence(self):
        db.set_development_developer(self.SLUG, developer_slug=self.DEV_SLUG,
                                     evidence_kind="developer_cv")
        payload = catalog.build_payload(db.get_development(self.SLUG), include_published=False)
        self.assertIsNone(payload["development"]["developer_evidence"])
        self.assertIsNone(payload["development"]["developer"])
        self.assertIsNotNone(db.get_development_developer(self.SLUG))

    def test_an_explicit_document_name_outranks_the_link(self):
        """The development's own document is the more direct evidence."""
        self.current_cv()
        dev = dict(db.get_development(self.SLUG), developer="Stated In Brochure")
        payload = catalog.build_payload(dev, include_published=False)
        self.assertEqual((payload.get("development") or {}).get("developer"),
                         "Stated In Brochure")
        self.assertIsNone(payload["development"]["developer_evidence"])

    def test_deleting_a_link_removes_the_developer_from_the_payload(self):
        db.set_development_developer(self.SLUG, developer_slug=self.DEV_SLUG,
                                     evidence_kind="developer_cv")
        db.clear_development_developer(self.SLUG)
        payload = catalog.build_payload(db.get_development(self.SLUG),
                                        include_published=False)
        self.assertIsNone((payload.get("development") or {}).get("developer"))


class FoldingTest(unittest.TestCase):
    """Folding duplicates must move links, not orphan them.

    `fold_developer_entities` deleted the duplicate on the assumption nothing
    referenced it. Once development links existed that assumption was false and
    folding left 9 developments pointing at a developer slug that no longer
    existed.
    """

    def test_a_fold_repoints_development_links(self):
        keep, duplicate, slug = "fold-keep", "fold-dupe", "fold-dev"
        if not db.get_development(slug):
            db.insert_development({"slug": slug, "name": "Fold Dev"},
                                  lifecycle_state="active", canonical_source="test")
        db.upsert_developer_entity(key="fold keep", slug=keep, name="Fold Keep")
        db.upsert_developer_entity(key="fold dupe", slug=duplicate, name="Fold Dupe")
        db.set_development_developer(slug, developer_slug=duplicate,
                                     evidence_kind="developer_cv")
        db.fold_developer_entities([{"duplicate": duplicate, "keep": keep,
                                     "key": "fold", "names": ["Fold Dupe"]}])
        link = db.get_development_developer(slug)
        self.assertEqual(link["developer_slug"], keep,
                         "the link must survive the fold")
        with db.transaction() as conn:
            conn.execute("DELETE FROM development_developer WHERE dev_slug=?", (slug,))
            conn.execute("DELETE FROM developers WHERE slug IN (?,?)", (keep, duplicate))
            conn.execute("DELETE FROM developments WHERE slug=?", (slug,))


class AdapterTest(unittest.TestCase):
    def _dev_and_payload(self):
        return ({"slug": "x", "name": "X", "location": "Tulum"},
                {"structured": {"description": "A development."},
                 "development": {"developer": "Fixture Builder",
                                 "developer_evidence": {"slug": "fixture-builder"}}})

    def test_wix_emits_the_developer_and_its_slug(self):
        dev, payload = self._dev_and_payload()
        with mock.patch.object(wix_service.freshness_module, "state_for",
                               return_value={"state": "fresh", "text": "", "as_of": "2026-12-01"}):
            fields = wix_service.build_listings_fields(dev, payload, generated_content={})
        self.assertEqual(fields["developer"], "Fixture Builder")
        self.assertEqual(fields["developerSlug"], "fixture-builder")

    def test_wix_omits_the_developer_when_none_is_known(self):
        dev = {"slug": "x", "name": "X", "location": "Tulum"}
        with mock.patch.object(wix_service.freshness_module, "state_for",
                               return_value={"state": "fresh", "text": "", "as_of": "2026-12-01"}):
            fields = wix_service.build_listings_fields(
                dev, {"structured": {"description": "d"}, "development": {}},
                generated_content={})
        self.assertNotIn("developer", fields)

    def test_casamigo_emits_the_developer_attribute(self):
        dev, payload = self._dev_and_payload()
        facts = payload_listing.build_facts(dev, payload, None)
        developer = [f for f in facts if f["key"] == "developer"]
        self.assertEqual(len(developer), 1)
        self.assertEqual(developer[0]["value"], "Fixture Builder")


if __name__ == "__main__":
    unittest.main()


class NameGuardTest(unittest.TestCase):
    """A document label must not disqualify a real company name.

    `development` sat in the "not a company" set, so `PRESTIGIA DEVELOPMENT` and
    `BLACK DEVELOPMENT GROUP` — two CVs that named their company outright — were
    discarded before they could be attributed.
    """

    def test_a_company_whose_name_contains_a_document_word_is_kept(self):
        from mcp_server import developer_entity as de
        for name in ("PRESTIGIA DEVELOPMENT", "BLACK DEVELOPMENT GROUP",
                     "GRUPO CONTRATA URBANA", "DESUR"):
            self.assertEqual(de._clean_name(name), name)

    def test_a_bare_document_word_is_not_a_company(self):
        from mcp_server import developer_entity as de
        for name in ("development", "desarrolladora", "developer", "project"):
            self.assertIsNone(de._clean_name(name))

    def test_a_trailing_document_word_is_a_cross_reference(self):
        from mcp_server import developer_entity as de
        for name in ("AKUA reference", "ACK project", "SOL plan"):
            self.assertIsNone(de._clean_name(name))
