# -*- coding: utf-8 -*-
"""Canonical place identity: aliases collapse, streets do not become areas.

The defects these tests pin down are the ones measured on the live site:
`Calle 38, Playa del Carmen` and `Tulum` sitting in the neighbourhood field,
and one neighbourhood arriving in 61 spellings.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from mcp_server import db, normalize, places

VOCAB = {
    "version": "test-1",
    "places": [
        {"id": "tulum", "type": "city", "label": "Tulum", "aliases": ["Tulum"]},
        {"id": "pdc", "type": "city", "label": "Playa del Carmen",
         "aliases": ["Playa del Carmen"]},
        {"id": "bacalar", "type": "city", "label": "Bacalar", "aliases": ["Bacalar"]},
        {"id": "tulum-centro", "type": "neighbourhood", "parent": "tulum",
         "label": "Tulum Centro", "aliases": ["Tulum Centro", "Centro"]},
        {"id": "pdc-centro", "type": "neighbourhood", "parent": "pdc",
         "label": "Centro", "aliases": ["Centro"]},
        {"id": "region-15", "type": "neighbourhood", "parent": "tulum",
         "label": "Región 15", "aliases": ["Región 15", "Region 15"]},
        {"id": "la-veleta", "type": "neighbourhood", "parent": "tulum",
         "label": "La Veleta", "aliases": ["La Veleta"]},
        {"id": "aldea-zama", "type": "community", "parent": "tulum",
         "label": "Aldea Zama", "aliases": ["Aldea Zama", "Aldea Zamá"]},
        {"id": "calle-38", "type": "street", "parent": "pdc",
         "label": "Calle 38", "aliases": ["Calle 38"]},
        {"id": "av-coba-sur", "type": "street", "parent": "pdc",
         "label": "Av. Coba Sur", "aliases": ["Av Coba Sur", "Avenida Coba Sur"]},
    ],
}


def _vocabulary():
    return places.Vocabulary.from_dict(VOCAB)


class AliasTest(unittest.TestCase):
    def test_accent_and_suffix_variants_collapse(self):
        vocab = _vocabulary()
        for raw in ("Región 15", "Region 15", "Region 15, Tulum", "Región 15 (Tulum)"):
            result = vocab.resolve_area(raw, "tulum")
            self.assertEqual(result.status, places.RESOLVED, raw)
            self.assertEqual(result.place.id, "region-15", raw)

    def test_whole_word_prefix_resolves_a_longer_source_value(self):
        result = _vocabulary().resolve_area("Aldea Zama Phase 2", "tulum")
        self.assertEqual(result.status, places.RESOLVED)
        self.assertEqual(result.place.id, "aldea-zama")

    def test_unknown_value_is_not_guessed(self):
        result = _vocabulary().resolve_area("Narnia", "tulum")
        self.assertEqual(result.status, places.UNRESOLVED)
        self.assertIsNone(result.place)


class ParentScopeTest(unittest.TestCase):
    def test_same_alias_is_ambiguous_without_a_parent(self):
        result = _vocabulary().resolve_area("Centro")
        self.assertEqual(result.status, places.AMBIGUOUS)
        self.assertEqual(
            {place.id for place in result.candidates},
            {"tulum-centro", "pdc-centro"},
        )

    def test_parent_selects_the_right_centro(self):
        vocab = _vocabulary()
        self.assertEqual(vocab.resolve_area("Centro", "tulum").place.id, "tulum-centro")
        self.assertEqual(vocab.resolve_area("Centro", "pdc").place.id, "pdc-centro")


class StreetAndCityTest(unittest.TestCase):
    def test_street_is_reported_as_a_street(self):
        result = _vocabulary().resolve_area("Calle 38, Playa del Carmen", "pdc")
        self.assertEqual(result.status, places.STREET_VALUE)
        self.assertEqual(result.place.id, "calle-38")

    def test_city_in_the_neighbourhood_field_is_not_a_neighbourhood(self):
        result = _vocabulary().resolve_area("Tulum", "tulum")
        self.assertEqual(result.status, places.CITY_VALUE)
        self.assertEqual(result.place.id, "tulum")

    def test_a_different_city_in_the_area_field_is_flagged(self):
        result = _vocabulary().resolve_area("Bacalar", "tulum")
        self.assertEqual(result.status, places.OTHER_CITY)

    def test_street_markers(self):
        for value in ("Calle 38", "Av. Coba Sur", "Avenida 10", "5th Avenue",
                      "Blvd. Colosio", "Carretera Tulum-Boca Paila"):
            self.assertTrue(places.is_street(value), value)
        for value in ("Region 15", "Aldea Zama", "La Veleta", "Puerto Aventuras"):
            self.assertFalse(places.is_street(value), value)


class GeographyTest(unittest.TestCase):
    def test_clean_area_resolves_both_fields(self):
        geo = places.geography(
            {"location": "Tulum", "zone": "Región 15"},
            {"region": "Region 15, Tulum"},
            vocabulary=_vocabulary(),
        )
        self.assertEqual(geo["city"]["place_id"], "tulum")
        self.assertEqual(geo["neighbourhood"]["place_id"], "region-15")
        self.assertEqual(geo["neighbourhood"]["sources"], ["zone", "region"])
        self.assertEqual(geo["issues"], [])

    def test_street_zone_leaves_the_neighbourhood_unresolved(self):
        geo = places.geography(
            {"location": "Playa del Carmen", "zone": "Calle 38, Playa del Carmen"},
            {},
            vocabulary=_vocabulary(),
        )
        self.assertEqual(geo["city"]["place_id"], "pdc")
        self.assertIsNone(geo["neighbourhood"]["place_id"])
        self.assertEqual(geo["street"]["place_id"], "calle-38")
        self.assertIn("zone_is_street", geo["issues"])

    def test_city_zone_does_not_become_a_neighbourhood(self):
        geo = places.geography(
            {"location": "Tulum", "zone": "Tulum"},
            {},
            vocabulary=_vocabulary(),
        )
        self.assertIsNone(geo["neighbourhood"]["place_id"])
        self.assertIn("zone_is_city", geo["issues"])

    def test_zone_and_region_naming_different_places_is_a_conflict(self):
        geo = places.geography(
            {"location": "Tulum", "zone": "Region 15"},
            {"region": "La Veleta"},
            vocabulary=_vocabulary(),
        )
        self.assertEqual(geo["neighbourhood"]["status"], "conflict")
        self.assertIsNone(geo["neighbourhood"]["place_id"])
        self.assertIn("neighbourhood_conflict", geo["issues"])

    def test_city_is_inferred_from_the_area_when_the_column_is_empty(self):
        geo = places.geography(
            {"location": None, "zone": "Centro, Playa del Carmen"},
            {},
            vocabulary=_vocabulary(),
        )
        self.assertEqual(geo["city"]["place_id"], "pdc")
        self.assertEqual(geo["neighbourhood"]["place_id"], "pdc-centro")
        self.assertIn("city_inferred_from_area", geo["issues"])

    def test_community_observed_in_the_zone_is_reported_as_a_community(self):
        geo = places.geography(
            {"location": "Tulum", "zone": "Aldea Zama"},
            {},
            vocabulary=_vocabulary(),
        )
        self.assertEqual(geo["community"]["place_id"], "aldea-zama")
        self.assertEqual(geo["neighbourhood"]["place_id"], "aldea-zama")

    def test_unknown_location_is_reported_not_invented(self):
        geo = places.geography(
            {"location": "Atlantis", "zone": "Narnia"},
            {},
            vocabulary=_vocabulary(),
        )
        self.assertEqual(geo["city"]["status"], places.UNRESOLVED)
        self.assertEqual(geo["neighbourhood"]["status"], places.UNRESOLVED)
        self.assertIn("city_unresolved", geo["issues"])


class RealVocabularyTest(unittest.TestCase):
    def test_checked_in_vocabulary_loads_and_has_unique_ids(self):
        vocab = places.default_vocabulary()
        ids = [place.id for place in vocab.places()]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertTrue(vocab.version)

    def test_measured_live_values_resolve(self):
        vocab = places.default_vocabulary()
        cases = {
            ("Tulum", "Region 15"): ("tulum", "region-15"),
            ("Tulum", "Tulum Centro"): ("tulum", "tulum-centro"),
            ("Tulum", "Aldea Zama Premium"): ("tulum", "aldea-zama"),
            ("Puerto Morelos", "Puerto Morelos Costa"): ("puerto-morelos", "puerto-morelos-costa"),
        }
        for (city_raw, zone_raw), (city_id, area_id) in cases.items():
            geo = places.geography(
                {"location": city_raw, "zone": zone_raw}, {}, vocabulary=vocab,
            )
            self.assertEqual(geo["city"]["place_id"], city_id, city_raw)
            self.assertEqual(geo["neighbourhood"]["place_id"], area_id, zone_raw)

    def test_measured_street_zone_keeps_the_street_out_of_the_area(self):
        geo = places.geography(
            {"location": "Playa del Carmen", "zone": "Av Coba Sur"}, {},
            vocabulary=places.default_vocabulary(),
        )
        self.assertEqual(geo["city"]["place_id"], "playa-del-carmen")
        self.assertIsNone(geo["neighbourhood"]["place_id"])
        self.assertEqual(geo["street"]["place_id"], "av-coba-sur")


class PropertyTypeTest(unittest.TestCase):
    def test_source_spellings_collapse(self):
        cases = {
            "Condo": "condo",
            "Casas": "house",
            "Villa": "villa",
            "Town": "townhouse",
            "departamento": "condo",
            "Local comercial": "commercial",
        }
        for raw, expected in cases.items():
            self.assertEqual(normalize.canonical_property_type(raw), expected, raw)

    def test_unknown_type_is_not_guessed(self):
        self.assertIsNone(normalize.canonical_property_type("Floating palace"))


class AssignmentStorageTest(unittest.TestCase):
    def setUp(self):
        from unittest import mock
        from mcp_server import config
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.patch = mock.patch.object(
            config, "CATALOG_DB", Path(self.dir.name) / "t.db"
        )
        self.patch.start()
        self.addCleanup(self.patch.stop)
        db._local.conn = None
        self.addCleanup(setattr, db._local, "conn", None)
        db.init_db()
        db.upsert_development({"slug": "d", "name": "D", "location": "Tulum",
                               "zone": "Region 15", "lifecycle_state": "active"})

    def test_assignment_round_trips_with_its_vocabulary_version(self):
        db.save_development_place_assignments("d", {
            "city": {
                "raw_value": "Tulum", "place_id": "tulum", "status": "resolved",
                "method": "exact", "vocabulary_version": "test-1",
                "evidence": {"issues": []}, "as_of": "2026-12-08T00:00:00+00:00",
            },
            "neighbourhood": {
                "raw_value": "Region 15", "place_id": "region-15",
                "status": "resolved", "method": "exact",
                "vocabulary_version": "test-1",
                "evidence": {"sources": ["zone"]},
                "as_of": "2026-12-08T00:00:00+00:00",
            },
        })
        stored = db.get_development_place_assignments("d")
        self.assertEqual(stored["city"]["place_id"], "tulum")
        self.assertEqual(stored["neighbourhood"]["vocabulary_version"], "test-1")
        self.assertEqual(stored["neighbourhood"]["evidence"]["sources"], ["zone"])

    def test_assignment_requires_a_status_and_version(self):
        with self.assertRaises(ValueError):
            db.save_development_place_assignments("d", {"city": {"place_id": "tulum"}})

    def test_unknown_development_is_refused(self):
        with self.assertRaises(ValueError):
            db.save_development_place_assignments("nope", {
                "city": {"status": "resolved", "vocabulary_version": "v"},
            })


if __name__ == "__main__":
    unittest.main()


class TownFromAddressTest(unittest.TestCase):
    """Owner 2026-12-25: town from the Google address only when location is empty."""

    def test_empty_location_takes_town_from_address(self):
        geo = places.geography({"location": None, "gmaps_formatted_address":
                                "Calle 28 Nte 267, Gonzalo Guerrero, 77720 Playa del Carmen, Q.R., México"})
        self.assertEqual(geo["city"]["status"], "resolved")
        self.assertEqual(geo["city"]["method"], "inferred_from_address")
        self.assertIn("city_inferred_from_address", geo["issues"])

    def test_unknown_town_stays_null(self):
        geo = places.geography({"location": None, "gmaps_formatted_address": "Main St, Nowhere, Mexico"})
        self.assertNotEqual(geo["city"]["status"], "resolved")

    def test_stated_location_wins(self):
        geo = places.geography({"location": "Tulum", "gmaps_formatted_address":
                                "77720 Playa del Carmen, Q.R., México"})
        self.assertNotEqual(geo["city"].get("method"), "inferred_from_address")
