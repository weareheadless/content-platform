# -*- coding: utf-8 -*-
"""Location resolution must propose, never guess.

The map point became a manual step because a geocoder could not tell a
development from a neighbour and a wrong pin looked like success
(`docs/listing-content-architecture.md` §5.9). These tests pin the three
outcomes and the corroboration rule that separates them.
"""
from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent


def _load_script():
    path = ROOT / "scripts" / "resolve_locations.py"
    spec = importlib.util.spec_from_file_location("resolve_locations", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


resolve_locations = _load_script()


def _dev(**over):
    dev = {"slug": "test-dev", "name": "Test Villas", "location": "Tulum",
           "zone": "Region 8"}
    dev.update(over)
    return dev


class EvidenceTest(unittest.TestCase):
    def test_a_map_link_coordinate_is_trusted(self):
        with mock.patch.object(resolve_locations, "_doc_texts", return_value=[]):
            found = resolve_locations.evidence(
                _dev(gmaps_url="https://www.google.com/maps?q=20.21,-87.46")
            )
        self.assertEqual(found["coords"], (20.21, -87.46))

    def test_a_quoted_street_address_is_read(self):
        text = "Ubicado en Calle 38 Norte, a dos cuadras del mar. Entrega 2027."
        with mock.patch.object(resolve_locations, "_doc_texts",
                               return_value=[("brochure.pdf", text)]):
            found = resolve_locations.evidence(_dev())
        self.assertIn("Calle 38 Norte", found["address"] or "")

    def test_documents_without_a_location_yield_nothing(self):
        text = "Amenidades: alberca, gym, rooftop. 2 y 3 recámaras."
        with mock.patch.object(resolve_locations, "_doc_texts",
                               return_value=[("brochure.pdf", text)]):
            found = resolve_locations.evidence(_dev())
        self.assertIsNone(found["address"])
        self.assertIsNone(found["coords"])


class CorroborationTest(unittest.TestCase):
    def test_a_candidate_naming_the_development_counts(self):
        candidate = {"name": "Test Villas", "address": "Region 8, Tulum"}
        self.assertTrue(resolve_locations._mentions(candidate, _dev()))

    def test_a_candidate_sharing_one_word_does_not_count(self):
        """The false positive that made this manual."""
        candidate = {"name": "Villas Beach Club", "address": "Tulum"}
        self.assertFalse(resolve_locations._mentions(candidate, _dev()))

    def test_an_echoed_street_is_a_resolution(self):
        candidate = {"name": "Some Place", "address": "Calle 38 Norte, Tulum"}
        self.assertTrue(resolve_locations._echoes_address(candidate, "Calle 38 Norte"))

    def test_a_different_street_is_not(self):
        candidate = {"name": "Some Place", "address": "Calle 12 Sur, Tulum"}
        self.assertFalse(resolve_locations._echoes_address(candidate, "Calle 38 Norte"))

    def test_no_quoted_address_never_echoes(self):
        candidate = {"name": "Some Place", "address": "Calle 38 Norte"}
        self.assertFalse(resolve_locations._echoes_address(candidate, None))


class OutcomeTest(unittest.TestCase):
    def test_a_source_coordinate_resolves(self):
        with mock.patch.object(resolve_locations, "_doc_texts", return_value=[]), \
             mock.patch.object(resolve_locations, "search") as search:
            result = resolve_locations.resolve(
                _dev(gmaps_url="https://maps.google.com/?q=20.21,-87.46"), "key",
            )
        self.assertEqual(result["outcome"], "resolve")
        search.assert_not_called()

    def test_a_street_the_lookup_echoes_resolves(self):
        candidate = {"name": "Test Villas", "address": "Calle 38 Norte, Tulum",
                     "latitude": 20.2, "longitude": -87.4, "place_id": "p"}
        with mock.patch.object(resolve_locations, "_doc_texts",
                               return_value=[("b.pdf", "Calle 38 Norte, Tulum")]), \
             mock.patch.object(resolve_locations, "search", return_value=[candidate]):
            result = resolve_locations.resolve(_dev(), "key")
        self.assertEqual(result["outcome"], "resolve")
        self.assertEqual(result["latitude"], 20.2)

    def test_an_unproven_candidate_is_only_proposed(self):
        candidate = {"name": "Unrelated Beach Club", "address": "Tulum",
                     "latitude": 20.2, "longitude": -87.4, "place_id": "p"}
        with mock.patch.object(resolve_locations, "_doc_texts", return_value=[]), \
             mock.patch.object(resolve_locations, "search", return_value=[candidate]):
            result = resolve_locations.resolve(_dev(), "key")
        self.assertEqual(result["outcome"], "propose")
        self.assertIn("candidate", result)

    def test_nothing_found_escalates(self):
        with mock.patch.object(resolve_locations, "_doc_texts", return_value=[]), \
             mock.patch.object(resolve_locations, "search", return_value=[]):
            result = resolve_locations.resolve(_dev(), "key")
        self.assertEqual(result["outcome"], "escalate")

    def test_a_proposal_carries_its_evidence(self):
        candidate = {"name": "Unrelated", "address": "Tulum", "latitude": 20.2,
                     "longitude": -87.4, "place_id": "p"}
        with mock.patch.object(resolve_locations, "_doc_texts",
                               return_value=[("b.pdf", "Calle 38 Norte, Tulum")]), \
             mock.patch.object(resolve_locations, "search", return_value=[candidate]):
            result = resolve_locations.resolve(_dev(), "key")
        if result["outcome"] == "propose":
            self.assertTrue(result["evidence"].get("quote"))


if __name__ == "__main__":
    unittest.main()


class AccuracyGateTest(unittest.TestCase):
    """Accuracy over filling: a lookup result is saved only if it is provably this one."""

    def _others(self, *rows):
        return [{"slug": s, "name": n, "gmaps_lat": la, "gmaps_lng": lo} for s, n, la, lo in rows]

    def test_a_point_outside_the_town_is_only_proposed(self):
        # petrus (Puerto Morelos) was pinned on "Petrus Condos" in Playa del Carmen.
        dev = _dev(slug="petrus", name="Petrus", location="Puerto Morelos")
        hit = {"outcome": "resolve", "latitude": 20.6262, "longitude": -87.0734,
               "candidate": {"name": "Petrus Condos"}, "evidence": {}}
        with mock.patch.object(resolve_locations, "_resolve", return_value=hit):
            result = resolve_locations.resolve(dev, "k", [])
        self.assertEqual(result["outcome"], "propose")
        self.assertIn("outside", result["reason"])

    def test_a_point_already_used_by_another_project_is_only_proposed(self):
        dev = _dev(slug="rio", name="Rio", location="Tulum")
        others = self._others(("akua", "Akua", 20.2100, -87.4600))
        hit = {"outcome": "resolve", "latitude": 20.2100, "longitude": -87.4600,
               "candidate": {"name": "Rio"}, "evidence": {}}
        with mock.patch.object(resolve_locations, "_resolve", return_value=hit):
            result = resolve_locations.resolve(dev, "k", others)
        self.assertEqual(result["outcome"], "propose")

    def test_phases_of_one_project_may_share_a_point(self):
        dev = _dev(slug="narai-tulum", name="Narai Tulum", location="Tulum")
        others = self._others(("narai", "Narai", 20.2100, -87.4600))
        self.assertIsNone(resolve_locations.conflicts(dev, 20.2100, -87.4600, None, others))

    def test_a_place_named_more_completely_by_another_development(self):
        dev = _dev(slug="petrus", name="Petrus", location="Playa del Carmen")
        others = self._others(("petrus-condos", "Petrus Condos", None, None))
        reason = resolve_locations.conflicts(dev, 20.63, -87.07,
                                             {"name": "Petrus Condos"}, others)
        self.assertIn("petrus-condos", reason or "")

    def test_exact_name_rules(self):
        dev = _dev(name="Tuane")
        ok = {"name": "Tuane Tulum", "types": ["establishment"]}
        self.assertTrue(resolve_locations.exact_name(ok, dev))
        for bad in (
            {"name": "Tuane Desarrollos", "types": ["establishment"]},   # extra word
            {"name": "Tuane", "types": ["route"]},                       # a street
            {"name": "Tuane", "types": ["establishment", "restaurant"]}, # a business
            {"name": "Tuane", "types": ["establishment", "lodging"]},    # a hotel
        ):
            self.assertFalse(resolve_locations.exact_name(bad, dev), bad)
        self.assertTrue(resolve_locations.exact_name(
            {"name": "Tuane Condos", "types": ["establishment", "lodging"]}, _dev(name="Tuane Condos")))

    def test_a_price_list_number_pair_is_not_a_location(self):
        dev = _dev(location="Tulum")
        self.assertFalse(resolve_locations.in_town(dev, 12.50, 100.00))
        self.assertFalse(resolve_locations.in_town(_dev(location=""), 20.21, -87.46))
