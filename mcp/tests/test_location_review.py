# -*- coding: utf-8 -*-
"""AI map-point adjudication: structure enforced, provider failure retried."""
from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from mcp_server import config, db, llm_chain, location_review, listing_review


def _provider(name="opencode"):
    return llm_chain.Provider(
        name=name, base_url="https://example.invalid/v1", api_key="k",
        model="deepseek-v4.1-flash",
    )


def _chat_response(payload, provider_name="opencode"):
    content = payload if isinstance(payload, str) else json.dumps(payload)
    return ({
        "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
    }, _provider(provider_name))


CANDIDATE = {
    "place_id": "place-acme",
    "name": "Acme Residences",
    "address": "Calle 38 Norte, Tulum, Q.R.",
    "latitude": 20.2100,
    "longitude": -87.4600,
    "types": ["establishment", "point_of_interest"],
}

ACCEPT = {
    "decision": "accept",
    "place_id": "place-acme",
    "confidence": "high",
    "reason": "Candidate name matches the development and the address matches the source.",
    "quote": "Calle 38 Norte, Tulum",
}


class _Base(unittest.TestCase):
    def setUp(self):
        handle = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        handle.close()
        self.db_path = Path(handle.name)
        patch = mock.patch.object(config, "CATALOG_DB", self.db_path)
        patch.start()
        self.addCleanup(patch.stop)
        db._local.conn = None
        self.addCleanup(setattr, db._local, "conn", None)
        db.init_db()
        self.slug = "acme"
        self._insert(self.slug, "Acme Residences")

    def _cleanup(self):
        try:
            db.close_conn()
        except Exception:
            pass
        for suffix in ("", "-wal", "-shm"):
            Path(str(self.db_path) + suffix).unlink(missing_ok=True)

    def tearDown(self):
        self._cleanup()

    def _insert(self, slug, name, **over):
        dev = {
            "slug": slug, "name": name, "location": "Tulum",
            "zone": "Region 8", "property_type": "Condo",
        }
        dev.update(over)
        db.insert_development(dev, lifecycle_state="active",
                              canonical_source="test")
        return db.get_development(slug)

    def _patch_inputs(self, candidates=None, excerpts=None):
        excerpts = excerpts if excerpts is not None else [
            {"document": "brochure.pdf",
             "excerpt": "Ubicado en Calle 38 Norte, Tulum. Entrega 2027."},
        ]
        candidates = [CANDIDATE] if candidates is None else candidates
        p1 = mock.patch.object(location_review, "source_excerpts",
                               return_value=excerpts)
        p2 = mock.patch.object(location_review, "gather_candidates",
                               return_value=candidates)
        p3 = mock.patch.object(listing_review, "_review_providers",
                               return_value=None)
        p1.start(); p2.start(); p3.start()
        self.addCleanup(p1.stop); self.addCleanup(p2.stop); self.addCleanup(p3.stop)

    def _others(self, *rows):
        return [dict(row) for row in rows]


class AcceptPersistenceTest(_Base):
    def test_accept_writes_pin_and_resolves_review_case(self):
        self._patch_inputs()
        case = db.open_review_case(
            "location_proposed", "medium", "Map point proposed for Acme",
            dev_slug=self.slug, evidence={"candidate": CANDIDATE},
            dedupe_key=f"location_proposed:{self.slug}",
        )
        with mock.patch.object(llm_chain, "chat", return_value=_chat_response(ACCEPT)):
            packet, decision = location_review.adjudicate(
                db.get_development(self.slug), "key", [],)
        self.assertEqual(decision["decision"], "accept")
        location_review.persist(db.get_development(self.slug), decision, packet, [case])

        dev = db.get_development(self.slug)
        self.assertAlmostEqual(dev["gmaps_lat"], CANDIDATE["latitude"])
        self.assertAlmostEqual(dev["gmaps_lng"], CANDIDATE["longitude"])
        self.assertEqual(dev["gmaps_formatted_address"], CANDIDATE["address"])
        self.assertIn("query_place_id=place-acme", dev["gmaps_url"])

        cases = db.list_review_cases(dev_slug=self.slug, limit=20)
        reviewed = [c for c in cases if c["id"] == case["id"]][0]
        self.assertEqual(reviewed["status"], "resolved")
        self.assertEqual(reviewed["resolved_by"], "location-agent")
        resolution = json.loads(reviewed["resolution_json"])
        for key in ("decision", "place_id", "reason", "quote", "model",
                    "provider", "decided_at"):
            self.assertIn(key, resolution)
        self.assertEqual(resolution["decision"], "accept")
        self.assertEqual(resolution["place_id"], "place-acme")


class StructuralGateTest(_Base):
    def _run(self, model_payload):
        self._patch_inputs()
        with mock.patch.object(llm_chain, "chat",
                               return_value=_chat_response(model_payload)):
            return location_review.adjudicate(
                db.get_development(self.slug), "key", [])

    def test_low_or_medium_confidence_never_pins(self):
        for confidence in ("low", "medium"):
            with self.subTest(confidence=confidence):
                payload = dict(ACCEPT, confidence=confidence)
                packet, decision = self._run(payload)
                self.assertEqual(decision["decision"], "reject")
                self.assertIn("confidence", decision["reason"])
                location_review.persist(db.get_development(self.slug),
                                        decision, packet, [])
                self.assertIsNone(db.get_development(self.slug)["gmaps_lat"])

    def test_place_id_not_in_candidates_never_pins(self):
        payload = dict(ACCEPT, place_id="not-a-candidate")
        packet, decision = self._run(payload)
        self.assertEqual(decision["decision"], "reject")
        self.assertIn("not one of the supplied candidates", decision["reason"])
        location_review.persist(db.get_development(self.slug),
                                decision, packet, [])
        self.assertIsNone(db.get_development(self.slug)["gmaps_lat"])

    def test_accept_without_quote_never_pins(self):
        payload = dict(ACCEPT, quote="")
        packet, decision = self._run(payload)
        self.assertEqual(decision["decision"], "reject")
        location_review.persist(db.get_development(self.slug),
                                decision, packet, [])
        self.assertIsNone(db.get_development(self.slug)["gmaps_lat"])

    def test_one_schema_repair_retry_recovers_invalid_json(self):
        self._patch_inputs()
        answers = [
            _chat_response("not json"),
            _chat_response(ACCEPT),
            _chat_response(ACCEPT),
        ]
        with mock.patch.object(llm_chain, "chat", side_effect=answers) as chat:
            _packet, decision = location_review.adjudicate(
                db.get_development(self.slug), "key", [])
        self.assertEqual(decision["decision"], "accept")
        # repair retry + the independent confirming adjudication
        self.assertEqual(chat.call_count, 3)

    def test_an_unconfirmed_acceptance_is_no_location(self):
        self._patch_inputs()
        reject = {"decision": "reject", "place_id": None, "confidence": "high",
                  "reason": "a different project", "quote": ""}
        answers = [_chat_response(ACCEPT), _chat_response(reject)]
        with mock.patch.object(llm_chain, "chat", side_effect=answers):
            _packet, decision = location_review.adjudicate(
                db.get_development(self.slug), "key", [])
        self.assertEqual(decision["decision"], "reject")
        self.assertIsNone(decision["place_id"])
        self.assertIn("disagreed", decision["reason"])

    def test_invalid_after_one_repair_does_not_pin(self):
        self._patch_inputs()
        with mock.patch.object(llm_chain, "chat",
                               side_effect=[_chat_response("bad"),
                                            _chat_response("still bad")]):
            packet, decision = location_review.adjudicate(
                db.get_development(self.slug), "key", [])
        self.assertEqual(decision["decision"], "reject")
        location_review.persist(db.get_development(self.slug),
                                decision, packet, [])
        self.assertIsNone(db.get_development(self.slug)["gmaps_lat"])


class NeighbourTest(_Base):
    def test_neighbour_pin_is_given_to_the_model_and_rejection_keeps_no_pin(self):
        self._patch_inputs()
        self._insert("neighbour", "Neighbour Condos")
        db.set_development_gmaps("neighbour", 20.2102, -87.4601,
                                 "Calle 38 Norte, Tulum")
        others = [{
            "slug": "neighbour", "name": "Neighbour Condos",
            "gmaps_lat": 20.2102, "gmaps_lng": -87.4601,
            "parent_slug": None, "lifecycle_state": "active",
        }]
        reject = {
            "decision": "reject",
            "place_id": None,
            "confidence": "high",
            "reason": "Candidate is the neighbouring development Neighbour Condos.",
            "quote": "Neighbour Condos",
        }
        captured = {}

        def fake_chat(**kwargs):
            captured["prompt"] = kwargs["messages"][0]["content"]
            return _chat_response(reject)

        case = db.open_review_case(
            "location_unresolved", "medium", "No source locates Acme",
            dev_slug=self.slug, evidence={"document": None, "quote": None},
            dedupe_key=f"location_unresolved:{self.slug}",
        )
        with mock.patch.object(llm_chain, "chat", side_effect=fake_chat):
            packet, decision = location_review.adjudicate(
                db.get_development(self.slug), "key", others)
        self.assertIn("Neighbour Condos", captured["prompt"])
        self.assertIn("neighbouring development", captured["prompt"])
        self.assertIn("If in doubt, reject", captured["prompt"])
        self.assertEqual(decision["decision"], "reject")
        location_review.persist(db.get_development(self.slug), decision, packet, [case])
        self.assertIsNone(db.get_development(self.slug)["gmaps_lat"])
        open_case = db.list_review_cases(dev_slug=self.slug, status="open")[0]
        self.assertEqual(open_case["case_type"], "location_unresolved")
        self.assertIn("neighbouring", open_case["evidence_json"])


class SamePinRuleTest(_Base):
    def test_accept_on_another_active_pin_is_refused(self):
        self._patch_inputs()
        self._insert("other", "Other Development")
        db.set_development_gmaps("other", 20.2101, -87.4601, "Tulum")
        others = self._others({
            "slug": "other", "name": "Other Development",
            "gmaps_lat": 20.2101, "gmaps_lng": -87.4601,
            "parent_slug": None, "lifecycle_state": "active",
        })
        with mock.patch.object(llm_chain, "chat", return_value=_chat_response(ACCEPT)):
            packet, decision = location_review.adjudicate(
                db.get_development(self.slug), "key", others)
        self.assertEqual(decision["decision"], "reject")
        self.assertIn("within 20 m", decision["reason"])

    def test_parent_and_unit_may_share_a_pin_when_reason_says_same_site(self):
        parent = self._insert("parent", "Parent Project")
        db.set_development_gmaps("parent", 20.2101, -87.4601, "Tulum")
        unit = self._insert("parent-unit-1", "Parent Unit 1")
        db.set_development_subject("parent-unit-1", subject_kind="unit",
                                   parent_slug="parent", unit_code="U1")
        unit = db.get_development("parent-unit-1")
        self.assertEqual(unit["parent_slug"], "parent")
        self._patch_inputs()
        others = self._others({
            "slug": "parent", "name": "Parent Project",
            "gmaps_lat": 20.2101, "gmaps_lng": -87.4601,
            "parent_slug": None, "lifecycle_state": "active",
        })
        payload = dict(
            ACCEPT,
            reason="Same site as its parent project Parent Project (unit/parent).",
        )
        with mock.patch.object(llm_chain, "chat", return_value=_chat_response(payload)):
            packet, decision = location_review.adjudicate(
                db.get_development(unit["slug"]), "key", others)
        self.assertEqual(decision["decision"], "accept")
        location_review.persist(db.get_development(unit["slug"]),
                                decision, packet, [])
        self.assertIsNotNone(db.get_development(unit["slug"])["gmaps_lat"])

    def test_parent_unit_without_same_site_reason_is_refused(self):
        parent = self._insert("parent", "Parent Project")
        db.set_development_gmaps("parent", 20.2101, -87.4601, "Tulum")
        unit = self._insert("parent-unit-1", "Parent Unit 1")
        db.set_development_subject("parent-unit-1", subject_kind="unit",
                                   parent_slug="parent", unit_code="U1")
        self._patch_inputs()
        others = self._others({
            "slug": "parent", "name": "Parent Project",
            "gmaps_lat": 20.2101, "gmaps_lng": -87.4601,
            "parent_slug": None, "lifecycle_state": "active",
        })
        with mock.patch.object(llm_chain, "chat", return_value=_chat_response(ACCEPT)):
            _packet, decision = location_review.adjudicate(
                db.get_development(unit["slug"]), "key", others)
        self.assertEqual(decision["decision"], "reject")


class ProviderUnavailableTest(_Base):
    def test_unavailable_makes_no_change_and_is_retried_later(self):
        self._patch_inputs()
        case = db.open_review_case(
            "location_unresolved", "medium", "No source locates Acme",
            dev_slug=self.slug, evidence={"document": None, "quote": None},
            dedupe_key=f"location_unresolved:{self.slug}",
        )
        before = db.get_development(self.slug)
        with mock.patch.object(llm_chain, "chat",
                               side_effect=llm_chain.LLMUnavailable("all refused")):
            packet, decision = location_review.adjudicate(
                db.get_development(self.slug), "key", [])
        self.assertTrue(decision.get("unavailable"))
        after = db.get_development(self.slug)
        self.assertIsNone(after["gmaps_lat"])
        # Nothing persisted: the case keeps its old evidence and updated_at.
        with mock.patch.object(llm_chain, "chat", return_value=_chat_response(ACCEPT)):
            retry_packet, retry_decision = location_review.adjudicate(
                db.get_development(self.slug), "key", [])
        self.assertEqual(retry_decision["decision"], "accept")
        self.assertFalse(retry_decision.get("cached"))
        self.assertEqual(before["updated_at"], after["updated_at"])
        self.assertEqual(case["evidence_json"],
                         db.list_review_cases(dev_slug=self.slug)[0]["evidence_json"])


class CacheTest(_Base):
    def test_same_input_hash_skips_the_model_call(self):
        self._patch_inputs()
        reject = {
            "decision": "reject",
            "place_id": None,
            "confidence": "high",
            "reason": "No candidate matches this project.",
            "quote": "",
        }
        case = db.open_review_case(
            "location_proposed", "medium", "Map point proposed for Acme",
            dev_slug=self.slug, evidence={"candidate": CANDIDATE},
            dedupe_key=f"location_proposed:{self.slug}",
        )
        with mock.patch.object(llm_chain, "chat",
                               return_value=_chat_response(reject)) as chat:
            packet, decision = location_review.adjudicate(
                db.get_development(self.slug), "key", [])
        self.assertEqual(chat.call_count, 1)
        location_review.persist(db.get_development(self.slug), decision, packet, [case])
        cases = db.list_review_cases(status="open", dev_slug=self.slug)
        stored_candidates, stored_decision = location_review.stored_inputs(cases)
        self.assertEqual(stored_decision["input_hash"], decision["input_hash"])

        with mock.patch.object(llm_chain, "chat",
                               side_effect=AssertionError("model called")) as chat2:
            packet2, decision2 = location_review.adjudicate(
                db.get_development(self.slug), "key", [],
                stored_candidates=stored_candidates,
                stored_decision=stored_decision)
        self.assertFalse(chat2.called)
        self.assertTrue(decision2.get("cached"))
        self.assertEqual(decision2["decision"], "reject")
        self.assertEqual(packet2["input_hash"], decision["input_hash"])


class CandidateGatheringTest(_Base):
    def test_gathers_queries_and_geocodes_and_dedupes_to_five(self):
        dev = db.get_development(self.slug)
        dev["marketer"] = "Acme Realty"
        excerpts = [{"document": "brochure.pdf",
                     "excerpt": "Ubicado en Calle 38 Norte, Tulum."}]
        queries = []

        def fake_search(query, key):
            queries.append(query)
            return [CANDIDATE]

        def fake_geocode(address, key):
            queries.append("GEOCODE:" + address)
            return dict(CANDIDATE, place_id="place-geo")

        many = [dict(CANDIDATE, place_id=f"p{i}", name=f"Place {i}")
                for i in range(8)]
        with mock.patch.object(location_review, "places_text_search",
                               side_effect=fake_search), \
             mock.patch.object(location_review, "geocode_address",
                               side_effect=fake_geocode):
            found = location_review.gather_candidates(dev, "key", excerpts=excerpts)
        self.assertTrue(any("Calle 38 Norte" in q for q in queries))
        self.assertTrue(any("Region 8" in q for q in queries))
        self.assertTrue(any("Acme Realty" in q for q in queries))
        self.assertTrue(any(q.startswith("GEOCODE:") for q in queries))
        self.assertLessEqual(len(found), location_review.MAX_CANDIDATES)
        place_ids = [c["place_id"] for c in found]
        self.assertEqual(len(place_ids), len(set(place_ids)))

        queries.clear()
        with mock.patch.object(location_review, "places_text_search",
                               side_effect=lambda q, k: (queries.append(q), many)[1]), \
             mock.patch.object(location_review, "geocode_address",
                               return_value=None):
            found = location_review.gather_candidates(dev, "key", excerpts=[])
        self.assertEqual(len(found), 5)


class DryRunTest(_Base):
    def test_dry_run_prints_decision_and_writes_nothing(self):
        resolve_locations = _load_resolver()
        self._patch_inputs()
        with mock.patch.object(llm_chain, "chat", return_value=_chat_response(ACCEPT)), \
             mock.patch.object(resolve_locations, "api_key", return_value="key"), \
             mock.patch("sys.argv", ["resolve_locations.py", "--dev", self.slug,
                                     "--apply", "--dry-run"]):
            out = io.StringIO()
            with redirect_stdout(out):
                code = resolve_locations.main()
        self.assertEqual(code, 0)
        self.assertIn("ACCEPT", out.getvalue())
        self.assertIn(self.slug, out.getvalue())
        self.assertIsNone(db.get_development(self.slug)["gmaps_lat"])


def _load_resolver():
    import importlib.util

    path = Path(__file__).resolve().parent.parent / "scripts" / "resolve_locations.py"
    spec = importlib.util.spec_from_file_location("resolve_locations_test_mod", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


if __name__ == "__main__":
    unittest.main()
